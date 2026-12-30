from __future__ import annotations

import datetime
import decimal
import enum
import re
import typing
import unicodedata

import pydantic
from pydantic import SerializerFunctionWrapHandler, model_serializer
from sqlmodel import Session

from actual.crypto import is_uuid
from actual.database import BaseModel, Transactions, get_attribute_by_table_name
from actual.exceptions import ActualError, ActualSplitTransactionError
from actual.schedules import Schedule
from actual.utils.conversions import decimal_to_cents


def get_normalized_string(value: str | None) -> str | None:
    """Normalization of string for comparison. Uses lowercase and Canonical Decomposition.

    See https://github.com/actualbudget/actual/blob/a22160579d6e1f7a17213561cec79c321a14525b/packages/loot-core/src/shared/normalisation.ts
    """
    if value is None:
        return None
    return unicodedata.normalize("NFD", value.lower())


class ConditionType(enum.StrEnum):
    IS = "is"
    IS_APPROX = "isapprox"
    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"
    CONTAINS = "contains"
    ONE_OF = "oneOf"
    IS_NOT = "isNot"
    DOES_NOT_CONTAIN = "doesNotContain"
    NOT_ONE_OF = "notOneOf"
    IS_BETWEEN = "isbetween"
    MATCHES = "matches"
    HAS_TAGS = "hasTags"
    ON_BUDGET = "onBudget"
    OFF_BUDGET = "offBudget"


class ActionType(enum.StrEnum):
    SET = "set"
    SET_SPLIT_AMOUNT = "set-split-amount"
    LINK_SCHEDULE = "link-schedule"
    PREPEND_NOTES = "prepend-notes"
    APPEND_NOTES = "append-notes"
    DELETE_TRANSACTIONS = "delete-transaction"


class BetweenValue(pydantic.BaseModel):
    """Used for `isbetween` rules."""

    num_1: int | float = pydantic.Field(alias="num1")
    num_2: int | float = pydantic.Field(alias="num2")

    def __str__(self) -> str:
        return f"({self.num_1}, {self.num_2})"

    @pydantic.model_validator(mode="after")
    def convert_value(self) -> BetweenValue:
        if isinstance(self.num_1, float):
            self.num_1 = decimal_to_cents(self.num_1)
        if isinstance(self.num_2, float):
            self.num_2 = decimal_to_cents(self.num_2)
        # sort the values
        self.num_1, self.num_2 = sorted((self.num_1, self.num_2))
        return self


class ValueType(enum.Enum):
    DATE = "date"
    ID = "id"
    STRING = "string"
    NUMBER = "number"
    BOOLEAN = "boolean"
    IMPORTED_PAYEE = "imported_payee"

    def is_valid(self, operation: ConditionType) -> bool:
        """Returns if a conditional operation for a certain type is valid. For example, if the value is of type string,
        then `RuleValueType.STRING.is_valid(ConditionType.GT)` will return false, because there is no logical
        greater than defined for strings."""
        if self == ValueType.DATE:
            return operation.value in ("is", "isapprox", "gt", "gte", "lt", "lte")
        elif self in (ValueType.STRING, ValueType.IMPORTED_PAYEE):
            return operation.value in (
                "is",
                "contains",
                "oneOf",
                "isNot",
                "doesNotContain",
                "notOneOf",
                "matches",
                "hasTags",
            )
        elif self == ValueType.ID:
            return operation.value in ("is", "isNot", "oneOf", "notOneOf", "onBudget", "offBudget")
        elif self == ValueType.NUMBER:
            return operation.value in ("is", "isapprox", "isbetween", "gt", "gte", "lt", "lte")
        else:
            # must be BOOLEAN
            return operation.value in ("is",)

    def validate(
        self,
        value: int | list[str] | str | datetime.date | BetweenValue | Schedule | None,
        operation: ConditionType | None = None,
    ) -> bool:
        if isinstance(value, list) and operation in (ConditionType.ONE_OF, ConditionType.NOT_ONE_OF):
            return all(self.validate(v, None) for v in value)
        if value is None:
            return True
        if self == ValueType.ID:
            # make sure it's an uuid
            return isinstance(value, str) and is_uuid(value)
        elif self in (ValueType.STRING, ValueType.IMPORTED_PAYEE):
            return isinstance(value, str)
        elif self == ValueType.DATE:
            try:
                res = bool(get_value(value, self))
            except ValueError:
                res = False
            return res
        elif self == ValueType.NUMBER:
            if operation == ConditionType.IS_BETWEEN:
                return isinstance(value, BetweenValue)
            else:
                return isinstance(value, int)
        else:
            # must be BOOLEAN
            return isinstance(value, bool)

    @classmethod
    def from_field(cls, field: str | None) -> ValueType:
        if field in ("account", "category", "payee"):
            return ValueType.ID
        elif field in ("notes",):
            return ValueType.STRING
        elif field in ("imported_payee",):
            return ValueType.IMPORTED_PAYEE
        elif field in ("date",):
            return ValueType.DATE
        elif field in ("cleared", "reconciled"):
            return ValueType.BOOLEAN
        elif field in ("amount",):
            return ValueType.NUMBER
        else:
            raise ValueError(f"Field '{field}' does not have a matching ValueType.")


def get_value(
    value: int | list[str] | str | BetweenValue | Schedule | datetime.date | None,
    value_type: ValueType,
) -> int | datetime.date | list[str] | str | BetweenValue | Schedule | None:
    """Converts the value to an actual value according to the type."""
    if value_type is ValueType.DATE:
        if isinstance(value, (datetime.date, Schedule)):
            return value
        elif isinstance(value, str):
            return datetime.datetime.strptime(value, "%Y-%m-%d").date()
        elif isinstance(value, int):
            return datetime.datetime.strptime(str(value), "%Y%m%d").date()
        else:
            raise ValueError(f"Value '{value}' of type '{type(value)}' cannot be converted to {value_type}.")
    elif value_type is ValueType.BOOLEAN:
        return int(bool(value))  # database accepts 0 or 1
    elif value_type in (ValueType.STRING, ValueType.IMPORTED_PAYEE):
        if value is None:
            return ""
        if isinstance(value, list):
            return [get_value(v, value_type) for v in value]  # type: ignore[misc]
        elif isinstance(value, str):
            return get_normalized_string(value)
        else:
            raise ValueError(f"Value '{value}' of type '{type(value)}' cannot be converted to {value_type}.")
    return value


def column_to_rule_field(column: typing.Any) -> typing.Any:
    """Converts a column name of the transactions table to the field name that Actual uses on rules."""
    return {"description": "payee", "acct": "account", "imported_description": "imported_payee"}.get(column, column)


def rule_field_to_column(field: str) -> str:
    """Converts the field name that Actual uses on rules to the column name of the transactions table."""
    return {"payee": "description", "account": "acct", "imported_payee": "imported_description"}.get(field, field)


def condition_evaluation(
    op: ConditionType,
    true_value: int | list[str] | str | datetime.date | BetweenValue | Schedule | None,
    self_value: int | list[str] | str | datetime.date | BetweenValue | Schedule | None,
    options: dict[str, typing.Any] | None = None,
    session: Session | None = None,
) -> bool:
    """Helper function to evaluate the condition based on the true_value, value found on the transaction, and the
    self_value, value defined on rule condition."""
    from actual.queries import get_account  # lazy import to prevent circular issues

    if true_value is None:
        if op == ConditionType.IS:
            return self_value is None
        elif op == ConditionType.IS_NOT:
            return self_value is not None
        # short circuit as other comparisons with NoneType are useless
        return False
    if isinstance(options, dict):
        # short circuit if the transaction should be and in/outflow but it isn't
        if options.get("outflow") is True and true_value > 0:  # type: ignore[operator]
            return False
        if options.get("inflow") is True and true_value < 0:  # type: ignore[operator]
            return False
    if isinstance(self_value, int) and isinstance(options, dict) and options.get("outflow") is True:
        # if it's an outflow, we use the negative value of self_value, that is positive
        self_value = -self_value
    # do comparison
    if op == ConditionType.IS:
        return self_value == true_value
    elif op == ConditionType.IS_NOT:
        return self_value != true_value
    elif op == ConditionType.IS_APPROX:
        if isinstance(true_value, datetime.date):
            # Actual uses two days as reference
            # https://github.com/actualbudget/actual/blob/98a7aac73667241da350169e55edd2fc16a6687f/packages/loot-core/src/server/accounts/rules.ts#L302-L304
            interval: datetime.timedelta | float = datetime.timedelta(days=2)
            if isinstance(self_value, Schedule):
                return self_value.is_approx(true_value, interval)  # type: ignore[arg-type]
        else:
            # Actual uses 7.5% of the value as threshold
            # https://github.com/actualbudget/actual/blob/243703b2f70532ec1acbd3088dda879b5d07a5b3/packages/loot-core/src/shared/rules.ts#L261-L263
            interval = round(abs(self_value) * 0.075, 2)  # type: ignore[arg-type]
        return self_value - interval <= true_value <= self_value + interval  # type: ignore[operator]
    elif op == ConditionType.ONE_OF:
        return true_value in self_value  # type: ignore[operator]
    elif op == ConditionType.CONTAINS:
        return self_value in true_value  # type: ignore[operator]
    elif op == ConditionType.MATCHES:
        return bool(re.search(self_value, true_value, re.IGNORECASE))  # type: ignore[arg-type]
    elif op == ConditionType.NOT_ONE_OF:
        return true_value not in self_value  # type: ignore[operator]
    elif op == ConditionType.DOES_NOT_CONTAIN:
        return self_value not in true_value  # type: ignore[operator]
    elif op == ConditionType.GT:
        return true_value > self_value  # type: ignore[operator]
    elif op == ConditionType.GTE:
        return true_value >= self_value  # type: ignore[operator]
    elif op == ConditionType.LT:
        return self_value > true_value  # type: ignore[operator]
    elif op == ConditionType.LTE:
        return self_value >= true_value  # type: ignore[operator]
    elif op == ConditionType.IS_BETWEEN:
        return self_value.num_1 <= true_value <= self_value.num_2  # type: ignore[union-attr, operator]
    elif op == ConditionType.HAS_TAGS:
        # this regex is not correct but is good enough, according to testing
        # taken from https://stackoverflow.com/a/26740753/12681470
        tags = re.findall(r"\#[\U00002600-\U000027BF\U0001f300-\U0001f64F\U0001f680-\U0001f6FF\w-]+", self_value)  # type: ignore[arg-type]
        return any(tag in true_value for tag in tags)  # type: ignore[operator]
    elif op == ConditionType.ON_BUDGET:
        account = get_account(session, true_value)  # type: ignore[arg-type]
        return account is not None and account.offbudget == 0
    elif op == ConditionType.OFF_BUDGET:
        account = get_account(session, true_value)  # type: ignore[arg-type]
        return account is not None and account.offbudget == 1
    else:
        raise ActualError(f"Operation {op} not supported")


@typing.overload
def _coerce_value(v: str | bool | int | BaseModel | None) -> str | bool | int | None: ...


@typing.overload
def _coerce_value(
    v: list[str] | Schedule | BetweenValue | list[BaseModel] | datetime.date,
) -> list[str] | Schedule | BetweenValue | datetime.date: ...


def _coerce_value(v: typing.Any) -> typing.Any:
    """Coerce convenience input types to their stored representations."""
    if isinstance(v, float):
        return decimal_to_cents(v)
    if isinstance(v, BaseModel):
        return str(v.id)
    if isinstance(v, list):
        return [str(item.id) if isinstance(item, BaseModel) else item for item in v]
    return v


class Condition(pydantic.BaseModel):
    """
    A condition does a single comparison check for a transaction. The `op` indicates the action type, usually being
    set to `IS` or `CONTAINS`, and the comparison is applied to a `field` with a certain ` value `. If the transaction
    value matches the condition, the `run` method returns `True`; otherwise it returns `False`. The individual condition
    cannot change the value of the transaction, as only the [Action][actual.rules.Action] can.

    **Important**: Actual shows the amount on frontend as decimal but handles it internally as cents. Make sure that, if
    you provide the `amount` rule manually, you either provide a number of cents, as an integer, or a float that gets
    automatically converted to cents. As an example, `50` will be interpreted as 50 cents, but `50.0` will be
    interpreted as 50 of the currency (or 5000 cents).

    The 'field' can be one of the following ('type' will be set automatically):

    - `imported_payee`: `type` must be `string` and `value` any string
    - `account`: `type` must be `id` and `value` a valid uuid
    - `category`: `type` must be `id` and `value` a valid uuid
    - `date`: `type` must be `date` and `value` a string in the date format `'2024-04-11'`
    - `payee`: `type` must be `id` and `value` a valid uuid
    - `notes`: `type` must be 'string' and `value` any string
    - `amount`: `type` must be `number` and format in cents
    - `amount_inflow`: `type` must be `number` and format in cents, will set `"options":{"inflow":true}`
    - `amount_outflow`: `type` must be `number` and format in cents, will set `"options":{"outflow":true}`

    Note that some fields have a different name on the transactions table: `description`, `acct` and
    `imported_description`. If you provide the column names, they will be converted on the background automatically to
    `payee`, `account` and `imported_payee` respectively, since these are the only names that Actual accepts on rules.
    """

    field: typing.Literal[
        "imported_payee",
        "account",
        "category",
        "date",
        "payee",
        "notes",
        "amount",
        "amount_inflow",
        "amount_outflow",
    ]
    op: ConditionType
    value: typing.Annotated[
        int | str | list[str] | Schedule | BetweenValue | datetime.date | None,
        pydantic.BeforeValidator(_coerce_value),
    ]
    type: ValueType = ValueType.ID
    options: dict[str, typing.Any] | None = None

    def __str__(self) -> str:
        v = f"'{self.value}'" if isinstance(self.value, str) or isinstance(self.value, Schedule) else str(self.value)
        return f"'{self.field}' {self.op.value} {v}"

    @model_serializer(mode="wrap")
    def serialize_model(self, handler: SerializerFunctionWrapHandler) -> typing.Any:
        """Returns valid dict for database insertion."""
        ret = handler(self)
        if not self.options:
            ret.pop("options", None)
        return ret

    def get_value(self) -> int | datetime.date | list[str] | str | BetweenValue | Schedule | None:
        return get_value(self.value, self.type)

    @pydantic.field_validator("field", mode="before")
    @classmethod
    def convert_field(cls, value: typing.Any) -> typing.Any:
        """If the user provides the column names of the transactions table, we convert them silently."""
        return column_to_rule_field(value)

    @pydantic.model_validator(mode="after")
    def convert_value(self) -> Condition:
        if self.field in ("amount_inflow", "amount_outflow") and self.options is None:
            self.options = {self.field.split("_")[1]: True}
            self.value = abs(self.value)  # type: ignore[arg-type]
            self.field = "amount"
        return self

    @pydantic.model_validator(mode="after")
    def check_operation_type(self) -> Condition:
        if "type" not in self.model_fields_set:
            self.type = ValueType.from_field(self.field)
        # check if types are fine
        if not self.type.is_valid(self.op):
            raise ValueError(f"Operation {self.op} not supported for type {self.type}")
        # make sure the data matches the value type
        if not self.type.validate(self.value, self.op):
            raise ValueError(f"Value {self.value} is not valid for type {self.type.name} and operation {self.op.name}")
        return self

    def run(self, transaction: Transactions) -> bool:
        attr = get_attribute_by_table_name(str(Transactions.__tablename__), rule_field_to_column(self.field))
        if attr is None:
            raise ActualError(f"Unknown condition field '{self.field}'.")
        true_value = get_value(getattr(transaction, attr), self.type)
        self_value = self.get_value()
        session = transaction._object_session()
        return condition_evaluation(self.op, true_value, self_value, self.options, session=session)


class Action(pydantic.BaseModel):
    """
    An Action does a single column change for a transaction. The `op` indicates the
    [ActionType][actual.rules.ActionType], usually being to SET a `field` with certain `value`.

    For the `op` `LINKED_SCHEDULE`, the operation will link the transaction to a certain schedule id that generated it.
    This is often done automatically when you create schedules, as they are also rules internally.

    For the `op` `SET_SPLIT_AMOUNT`, the transaction will be split into multiple different splits depending on the
    method defined by the user, being it on `fixed-amount`, `fixed-percent` or `remainder`. The method will be stored
    under `options` with the format `{"method": "remainder", "splitIndex": 1}`, indicating both the method of splitting
    but also which index that split will take.

    The `field` can be one of the following (`type` will be set automatically based on the database):

    - `category`: `type` must be `id` and `value` a valid uuid
    - `payee`: `type` must be `id` `value` a valid uuid (additional `"options":{"splitIndex":0}`)
    - `notes`: `type` must be `string` and `value` any string
    - `cleared`: `type` must be `boolean` and `value` is a literal True/False (additional `"options":{"splitIndex":0}`)
    - `account`: `type` must be `id` and `value` an uuid
    - `date`: `type` must be `date` and `value` a string in the date format `"2024-04-11"`
    - `amount`: `type` must be `number` and format in cents

    Note that some fields have a different name on the transactions table: `description` and `acct`. If you provide the
    column names, they will be converted on the background automatically to `payee` and `account` respectively, since
    these are the only names that Actual accepts on rules.
    """

    field: typing.Literal["category", "payee", "notes", "cleared", "account", "date", "amount"] | None = None
    op: ActionType = pydantic.Field(ActionType.SET, description="Action type to apply (default changes a column).")
    value: typing.Annotated[
        str | bool | int | None,
        pydantic.BeforeValidator(_coerce_value),
    ]
    type: ValueType = ValueType.ID
    options: dict[str, str | int] | None = None

    def __str__(self) -> str:
        if self.op in (ActionType.SET, ActionType.LINK_SCHEDULE):
            split_info = ""
            split_index = self.get_split_index()
            if split_index > 0:
                split_info = f" at Split {split_index}"
            field_str = f" '{self.field}'" if self.field else ""
            return f"{self.op.value}{field_str}{split_info} to '{self.value}'"
        elif self.op == ActionType.SET_SPLIT_AMOUNT:
            method = self.options.get("method", "") if self.options else ""
            split_index_str = str(self.options.get("splitIndex", "")) if self.options else ""
            return f"allocate a {method} at Split {split_index_str}: {self.value}"
        elif self.op in (ActionType.APPEND_NOTES, ActionType.PREPEND_NOTES):
            return (
                f"append to notes '{self.value}'"
                if self.op == ActionType.APPEND_NOTES
                else f"prepend to notes '{self.value}'"
            )
        elif self.op == ActionType.DELETE_TRANSACTIONS:
            return "delete transaction"
        # We don't want to fail __str__ whenever a new action has been included, so we use a sensible default.
        return f"{self.op.value} '{self.value}'"

    @model_serializer(mode="wrap")
    def serialize_model(self, handler: SerializerFunctionWrapHandler) -> typing.Any:
        """Returns valid dict for database insertion."""
        ret = handler(self)
        if not self.options:
            ret.pop("options", None)
        return ret

    @pydantic.field_validator("field", mode="before")
    @classmethod
    def convert_field(cls, value: typing.Any) -> typing.Any:
        """If the user provides the column names of the transactions table, we convert them silently."""
        return column_to_rule_field(value)

    @pydantic.field_validator("value", mode="before")
    @classmethod
    def convert_value(cls, value: typing.Any, info: pydantic.ValidationInfo) -> typing.Any:
        if info.data.get("field") == "cleared" and value in (0, 1):
            return bool(value)
        return value

    @pydantic.model_validator(mode="after")
    def check_operation_type(self) -> Action:
        if "type" not in self.model_fields_set:
            if self.field is not None:
                self.type = ValueType.from_field(self.field)
            elif self.op == ActionType.LINK_SCHEDULE:
                self.type = ValueType.ID
            elif self.op == ActionType.SET_SPLIT_AMOUNT:
                self.type = ValueType.NUMBER
            elif self.op == ActionType.DELETE_TRANSACTIONS:
                # actual seems to store both types as equivalents
                # [{"op":"delete-transaction","value":null,"options":{}}]
                # [{"op":"delete-transaction","field":"category","value":null,"type":"id","options":{}}]
                self.type = ValueType.ID
        # questionable choice from the developers to set it to ID, I hope they fix it at some point, but we change it
        if self.op in (ActionType.APPEND_NOTES, ActionType.PREPEND_NOTES):
            self.type = ValueType.STRING
        # make sure the data matches the value type
        if not self.type.validate(self.value):
            raise ValueError(f"Value {self.value} is not valid for type {self.type.name}")
        return self

    def get_split_index(self) -> int:
        """Extract splitIndex from options as an int."""
        if self.options is None:
            return 0
        return int(self.options.get("splitIndex", 0))

    def get_value(self) -> int | datetime.date | str | None:
        """Value to write to the transaction. Unlike [Condition.get_value][actual.rules.Condition.get_value],
        string values are not normalized, matching Actual's rule engine."""
        if self.type in (ValueType.STRING, ValueType.IMPORTED_PAYEE) and isinstance(self.value, str):
            return self.value
        return get_value(self.value, self.type)  # type: ignore[return-value]

    def run(self, transaction: Transactions) -> None:
        """Runs the action on the transaction, regardless of the condition. For the condition based rule, see
        [Rule.run][actual.rules.Rule.run]."""
        if self.op == ActionType.SET:
            attr = get_attribute_by_table_name(str(Transactions.__tablename__), rule_field_to_column(str(self.field)))
            value = self.get_value()
            # if the split index is existing, modify instead the split transaction
            split_index = self.get_split_index()
            if split_index and len(transaction.splits) >= split_index:
                transaction = transaction.splits[split_index - 1]
            # set the value
            if self.type == ValueType.DATE:
                transaction.set_date(value)  # type: ignore[arg-type]
            elif attr == "payee_id":
                # this has to be handled separately since, when setting a transfer payee, a transfer transaction needs
                # to be created
                from actual.queries import set_transaction_payee

                # get inner session from object
                session = transaction._object_session()
                set_transaction_payee(session, transaction, value)  # type: ignore[arg-type]
            else:
                setattr(transaction, attr, value)  # type: ignore[arg-type]
        elif self.op == ActionType.LINK_SCHEDULE:
            transaction.schedule_id = self.value  # type: ignore[assignment]
        # for the notes rule, check if the rule was already applied since actual does not do that.
        # this should ensure the prefix or suffix is not applied multiple times
        elif self.op == ActionType.APPEND_NOTES:
            notes = transaction.notes or ""
            if not notes.endswith(self.value):  # type: ignore[arg-type]
                transaction.notes = f"{notes}{self.value}"
        elif self.op == ActionType.PREPEND_NOTES:
            notes = transaction.notes or ""
            if not notes.startswith(self.value):  # type: ignore[arg-type]
                transaction.notes = f"{self.value}{notes}"
        elif self.op == ActionType.DELETE_TRANSACTIONS:
            transaction.tombstone = 1
        else:
            raise ActualError(f"Operation {self.op} not supported")


class Rule(pydantic.BaseModel):
    """Contains an individual rule, with multiple conditions and multiple actions. Can only be used
    on a single transaction at a time. You can evaluate if the rule would activate without doing any changes on the
    transaction by calling the `evaluate` method.

    Note that the frontend refers to the operation as either 'all' or 'any', but stores them as 'and' and 'or'
    respectively on the database. If you provide the frontend values, they will be converted on the background
    automatically.
    """

    conditions: list[Condition] = pydantic.Field(
        ..., description="List of conditions that need to be met (one or all) in order for the actions to be applied."
    )
    operation: typing.Literal["and", "or", "any", "all"] = pydantic.Field(
        "and", description="Operation to apply for the rule evaluation. If 'all' or 'any' need to be evaluated."
    )
    actions: list[Action] = pydantic.Field(..., description="List of actions to apply to the transaction.")
    stage: typing.Literal["pre", "post", None] = pydantic.Field(
        None, description="Stage in which the rule will be evaluated (default None)"
    )

    @pydantic.model_validator(mode="before")
    def correct_operation(cls, value: typing.Any) -> typing.Any:
        """If the user provides the same `all` or `any` that the frontend provides, we fix it silently to `and` and
        `or` respectively."""
        if value.get("operation") == "all":
            value["operation"] = "and"
        elif value.get("operation") == "any":
            value["operation"] = "or"
        return value

    def __str__(self) -> str:
        """Returns a readable string representation of the rule."""
        operation = "all" if self.operation == "and" else "any"
        conditions = f" {self.operation} ".join([str(c) for c in self.conditions])
        actions = ", ".join([str(a) for a in self.actions])
        return f"If {operation} of these conditions match {conditions} then {actions}"

    def set_split_amount(self, transaction: Transactions) -> list[Transactions]:
        """Run the rules from setting split amounts."""
        from actual.queries import create_split  # lazy import to prevert circular issues

        # get actions that split the transaction
        split_amount_actions = [action for action in self.actions if action.op == ActionType.SET_SPLIT_AMOUNT]
        if not split_amount_actions or len(transaction.splits) or transaction.is_child:
            return []  # nothing to create
        # get inner session from object
        session = transaction._object_session()
        # first, do all entries that have fixed values
        split_by_index: list[Transactions] = [None for _ in range(len(split_amount_actions))]  # type: ignore[misc]
        fixed_split_amount_actions = [a for a in split_amount_actions if a.options["method"] == "fixed-amount"]  # type: ignore[index]
        remainder = transaction.amount
        for action in fixed_split_amount_actions:
            remainder -= action.value  # type: ignore[operator]
            split = create_split(session, transaction, decimal.Decimal(action.value) / 100)  # type: ignore[arg-type]
            split_by_index[action.get_split_index() - 1] = split
        # now do the ones with a percentage amount
        percent_split_amount_actions = [a for a in split_amount_actions if a.options["method"] == "fixed-percent"]  # type: ignore[index]
        amount_to_distribute = remainder
        for action in percent_split_amount_actions:
            value = round(amount_to_distribute * action.value / 100, 0)  # type: ignore[operator]
            remainder -= value  # type: ignore[operator, assignment]
            split = create_split(session, transaction, decimal.Decimal(value) / 100)
            split_by_index[action.get_split_index() - 1] = split
        # now, divide the remainder equally between the entries
        remainder_split_amount_actions = [a for a in split_amount_actions if a.options["method"] == "remainder"]  # type: ignore[index]
        if not len(remainder_split_amount_actions) and remainder:
            # create a virtual split that contains the leftover remainders
            split = create_split(session, transaction, decimal.Decimal(remainder) / 100)
            split_by_index.append(split)
        elif len(remainder_split_amount_actions):
            amount_per_remainder_split = round(remainder / len(remainder_split_amount_actions), 0)  # type: ignore[operator]
            for action in remainder_split_amount_actions:
                split = create_split(session, transaction, decimal.Decimal(amount_per_remainder_split) / 100)
                remainder -= amount_per_remainder_split  # type: ignore[operator, assignment]
                split_by_index[action.get_split_index() - 1] = split
            # The last non-fixed split will be adjusted for the remainder
            split_by_index[remainder_split_amount_actions[-1].get_split_index() - 1].amount += remainder  # type: ignore[operator]
        # make sure the splits are still valid and the sum equals the parent
        if sum(s.amount for s in split_by_index) != transaction.amount:  # type: ignore[misc]
            raise ActualSplitTransactionError("Splits do not match amount of parent transaction.")
        transaction.is_parent, transaction.is_child = 1, 0
        # make sure the splits are ordered correctly
        for idx, split in enumerate(split_by_index):
            split.sort_order = -idx - 2
        return split_by_index

    def evaluate(self, transaction: Transactions) -> bool:
        """Evaluates the rule on the transaction, without applying any action."""
        op = any if self.operation == "or" else all
        return op(c.run(transaction) for c in self.conditions)

    def run(self, transaction: Transactions) -> bool:
        """Runs the rule on the transaction, calling evaluate, and if the return is `True` then running each of
        the actions."""
        if condition_met := self.evaluate(transaction):
            splits = self.set_split_amount(transaction)
            if splits:
                transaction.splits = splits
            for action in self.actions:
                if action.op == ActionType.SET_SPLIT_AMOUNT:
                    continue  # handle in the create_splits
                action.run(transaction)
        return condition_met


@pydantic.dataclasses.dataclass
class RuleSet:
    """
    A RuleSet is a collection of [Conditions][actual.rules.Condition] and [Actions][actual.rules.Action] that will
    evaluate for one or more transactions.

    The [Conditions][actual.rules.Condition] are list of logical comparisons that will compare fields from the
    transaction to stored values. If all conditions from a Transaction are met (or any, if the Rule has an `or`
    operation), then the actions will be applied.

    The actions are a list of changes that will be applied to the transaction.

    **Full example ruleset**: "If all of these conditions match 'notes' contains 'foo' then set 'notes' to 'bar'"

    To create that rule set, you can do:

    ```python
    RuleSet(rules=[
        Rule(
            # all of these conditions match
            operation="and",
            # 'notes' contains 'foo'
            conditions=[Condition(field="notes", op=ConditionType.CONTAINS, value="foo")],
            # set 'notes' to 'bar'
            actions=[Action(field="notes", value="bar")],
        )
    ])
    ```
    """

    rules: list[Rule]

    def __str__(self) -> str:
        """Returns a readable string representation of the ruleset."""
        return "\n".join([str(r) for r in self.rules])

    def __iter__(self) -> typing.Iterator[Rule]:
        """Returns an iterator over the rules in the ruleset."""
        return iter(self.rules)

    def _run(
        self,
        transaction: Transactions | typing.Sequence[Transactions],
        stage: typing.Literal["pre", "post", None],
    ) -> None:
        for rule in [r for r in self.rules if r.stage == stage]:
            if isinstance(transaction, Transactions):
                rule.run(transaction)
            else:
                for t in transaction:
                    rule.run(t)

    def run(
        self,
        transaction: Transactions | typing.Sequence[Transactions],
        stage: typing.Literal["all", "pre", "post", None] = "all",
    ) -> None:
        """
        Runs the rules of the Ruleset for every transaction on the list.

        If `stage` is set to 'all' (default), all rules are run in the order `pre` -> `None` -> `post`.
        You can provide a value to run only a certain stage of rules.

        If necessary, you can also individually select the rules you want to run by initializing a new ruleset from
        the original one, or select individual rules from, by using the list of rules `RuleSet.rules`.
        """
        if stage == "all":
            self._run(transaction, "pre")
            self._run(transaction, None)
            self._run(transaction, "post")
        else:
            self._run(transaction, stage)  # noqa

    def add(self, rule: Rule) -> None:
        """Adds a new rule to the ruleset."""
        self.rules.append(rule)
