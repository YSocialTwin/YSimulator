"""
A join whose tables SQLite reads in the order written.

The SQL feeds look at the posts of a few recent rounds. Without statistics SQLite may instead
read ``post``, which grows with every simulated day, and only then check the round. In SQLite
``CROSS JOIN`` keeps the order of the tables; other databases get an ordinary join.
"""

from itertools import product

from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.selectable import Join


class _OrderedJoin(Join):
    inherit_cache = True


@compiles(_OrderedJoin)
def _compile_join(element, compiler, **kw):
    return compiler.visit_join(element, **kw)


@compiles(_OrderedJoin, "sqlite")
def _compile_cross_join(element, compiler, asfrom=False, from_linter=None, **kw):
    if from_linter:
        from_linter.edges.update(product(element.left._from_objects, element.right._from_objects))
    kw.update(asfrom=True, from_linter=from_linter)
    return "%s CROSS JOIN %s ON %s" % (
        compiler.process(element.left, **kw),
        compiler.process(element.right, **kw),
        compiler.process(element.onclause, **kw),
    )


def ordered_join(first, *steps):
    """``first`` joined with each ``(table, condition)`` of ``steps``, read in that order."""
    joined = getattr(first, "__table__", first)
    for table, condition in steps:
        joined = _OrderedJoin(joined, getattr(table, "__table__", table), condition)
    return joined
