"""The page of results every list endpoint of the REST API returns, and its query parameters.

Each list has a stable order, so a client can fetch it page by page with
``offset``. The shape is Ninja's own ``LimitOffsetPagination``'s, as netrecon's is.
"""

from collections.abc import Sequence

from django.db.models import Model, QuerySet
from ninja import Field, Schema

MAX_LIMIT = 1000
# The largest integer SQLite can bind, so a bigger offset is a 422 rather than an OverflowError.
MAX_OFFSET = 2**63 - 1


class PageParams(Schema):
    limit: int = Field(100, ge=1, le=MAX_LIMIT, description="How many items at most.")
    offset: int = Field(0, ge=0, le=MAX_OFFSET, description="How many items to skip.")


class Page[T](Schema):
    count: int = Field(description="How many items there are in all.")
    items: list[T]


def paginate[M: Model, T: Schema](
    rows: QuerySet[M], page: PageParams, schema: type[T], *, order: Sequence[str] = ("pk",), **filters: object
) -> Page[T]:
    """Apply the filters that were given, false ones included, then count and page the rows in ``order``."""
    matches = rows.filter(**{key: value for key, value in filters.items() if value is not None}).order_by(*order)
    items = [schema.model_validate(row) for row in matches[page.offset : page.offset + page.limit]]
    return Page(count=matches.count(), items=items)
