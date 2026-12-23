from __future__ import annotations

from datacontract.model.exceptions import DataContractException


def _from_sqlglot_INTERVAL(cls, precision_or_span=None, nullable=None):
    from ibis.backends.sql.datatypes import BigQueryType
    from ibis.common.exceptions import IbisTypeError

    if precision_or_span is None and cls.default_interval_precision is None:
        raise IbisTypeError(
            "Interval precision is None: BigQuery reports INTERVAL columns without a unit. "
            "Set DATACONTRACT_BIGQUERY_INTERVAL_PRECISION (for example 'D') to read them."
        )
    return super(BigQueryType, cls)._from_sqlglot_INTERVAL(precision_or_span, nullable=nullable)


def apply_bigquery_compatibility_patch(interval_precision: str | None) -> None:
    """BigQuery reports an INTERVAL without a unit, which ibis cannot read unless it has a default unit.
    Ibis may ship its own default or can be overrided.
    """
    import ibis.expr.datatypes as dt
    from ibis.backends.sql.datatypes import BigQueryType

    BigQueryType._from_sqlglot_INTERVAL = classmethod(_from_sqlglot_INTERVAL)
    if not interval_precision:
        return
    try:
        dt.Interval(interval_precision)
    except Exception as e:
        raise DataContractException(
            type="bigquery-connection",
            name="invalid_interval_precision",
            reason=f"'{interval_precision}' is not an interval unit (for example 'D', 's' or 'ms'): {e}",
            engine="datacontract-cli",
        )
    BigQueryType.default_interval_precision = interval_precision
