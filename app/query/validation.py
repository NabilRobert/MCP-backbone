"""The safety brain of this whole project. Before any SQL an AI client
sends is allowed anywhere near the real database, this file reads it and
decides: is this actually a safe, read-only question, or something that
could change/damage data? If it's not obviously safe, it's rejected here
-- the database connection is never even opened."""

import sqlglot
from sqlglot import exp

# Anything that writes, in any form -- including hidden inside a CTE or a
# SELECT INTO. See Phase 6 spike 2: checking only the top-level statement
# type misses both of those, since they parse with a top-level type of
# Select. Walking the whole tree catches them regardless of nesting depth.
WRITE_NODE_TYPES = (exp.Insert, exp.Update, exp.Delete, exp.Into, exp.Create, exp.Drop, exp.Alter)

# sqlglot gives every function it recognizes (COUNT, COALESCE, DATE_TRUNC,
# ...) its own named node type; anything it doesn't recognize -- a
# user-defined function, or a builtin like pg_sleep -- falls back to
# exp.Anonymous. See Phase 6 spike 1: that's exactly how a SECURITY
# DEFINER write slips past a "single SELECT" check. Default to rejecting
# all of them; add a name here only for a specific, reviewed, known-safe
# case.
#
# The names below are Postgres date/time builtins (docs section 9.9) that
# sqlglot happens not to model. Each only computes a value from its
# arguments or the clock: none writes, sleeps, locks, or reads files or
# server settings. age() was refused in the v2 accuracy benchmark's dev
# check (2026-11-09); the rest are the neighbours sqlglot also misses.
# Only unqualified calls match (see _reject_unless_allowed).
ALLOWED_ANONYMOUS_FUNCTIONS: frozenset[str] = frozenset(
    {
        "age",
        "clock_timestamp",
        "date_subtract",
        "isfinite",
        "make_date",
        "make_timestamptz",
        "statement_timestamp",
        "timeofday",
        "timezone",
        "transaction_timestamp",
    }
)

# The longest string repeat(), lpad() or rpad() may build. Each takes a
# length, and "repeat('x', 500000000)" makes Postgres build 500 MB and
# hand it to this server: one cheap query that exhausts memory. Padding
# a code or a month number needs a handful of characters; 1,000 leaves
# room for any real use. Only a whole-number literal is accepted, since a
# column or an expression could be any size.
MAX_GENERATED_LENGTH = 1_000

# The longest SQL text accepted, in characters. Parsing runs on the event
# loop, so its time is every caller's wait: a 1.3 MB query (an IN list of
# 200,000 numbers) took about 2.7 s to parse, and 20,000 characters take
# about 0.05 s. The longest query in the benchmarks is under 1,000.
MAX_SQL_LENGTH = 20_000

# If a query doesn't already say how many rows to return, we cap it at
# this many -- stops one accidental "give me everything" query from
# pulling back millions of rows.
DEFAULT_LIMIT = 1000


class QueryRejected(Exception):
    """Raised whenever a query fails one of the safety checks below.
    reason is a short, human-readable explanation of exactly which check
    failed -- shown back to whoever (or whatever AI) sent the query."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def validate_and_normalize(sql: str) -> str:
    """Runs a piece of SQL text through every safety check, in order.
    If all checks pass, returns a cleaned-up version of the SQL
    (guaranteed to have a row limit) that's actually safe to run. If any
    check fails, raises QueryRejected and never returns -- the caller
    never gets a "maybe safe" answer, only "safe" or "rejected"."""

    # Check 0: is it short enough to parse? (see MAX_SQL_LENGTH)
    if len(sql) > MAX_SQL_LENGTH:
        raise QueryRejected(
            f"the query is {len(sql):,} characters long; the most allowed is "
            f"{MAX_SQL_LENGTH:,}. Shorten it, for example with a join instead of a long IN list"
        )

    # Check 1: can this even be understood as SQL at all? sqlglot is a
    # library that reads SQL text and turns it into a structured,
    # inspectable representation (like a grammar tree for a sentence).
    # If it can't do that, we definitely can't trust it.
    try:
        statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except Exception as exc:
        raise QueryRejected(f"could not parse SQL: {exc}") from exc

    # Check 2: is it exactly ONE query? "select 1; drop table x;" would
    # parse as two separate statements -- reject anything that isn't a
    # single one, so there's no way to sneak a second, dangerous
    # statement in after a harmless-looking first one.
    if len(statements) != 1:
        raise QueryRejected("exactly one SQL statement is required")

    statement = statements[0]

    # Check 3: is the statement a read? A plain SELECT, or SELECTs joined
    # by UNION, INTERSECT or EXCEPT (one "set operation"). Anything else
    # (UPDATE, DELETE, DROP, ...) is rejected immediately. Checks 4 to 6
    # walk the whole tree, so every branch of a set operation gets them too.
    if not isinstance(statement, exp.Select | exp.SetOperation):
        raise QueryRejected("only SELECT statements are allowed")

    # Check 4: does this SELECT have a write hidden somewhere INSIDE it?
    # This sounds unlikely, but it's a real trick: SQL lets you nest a
    # separate "mini-query" (a CTE, written as "WITH ... AS (...)")
    # inside a SELECT, and that nested part can itself be a write. A
    # query can look exactly like an innocent SELECT at a glance while
    # secretly containing "WITH x AS (DELETE FROM important_table ...)
    # SELECT * FROM x". Walking the entire structure (not just the
    # outermost layer) catches this.
    write_nodes = list(statement.find_all(*WRITE_NODE_TYPES))
    if write_nodes:
        kinds = sorted({type(node).__name__ for node in write_nodes})
        raise QueryRejected(f"query contains a write operation: {', '.join(kinds)}")

    # Check 5: does it lock rows (FOR UPDATE, FOR SHARE)? A lock writes
    # nothing, but it makes other sessions' writes wait. Postgres refuses
    # one in a READ ONLY transaction anyway; this gives a clearer reason.
    if statement.find(exp.Lock):
        raise QueryRejected(
            "row locks (FOR UPDATE, FOR SHARE) aren't allowed: they make other sessions wait"
        )

    # Check 6: does the query call any function we haven't explicitly
    # allowed? Ordinary, well-known functions (COUNT, LOWER, SUM, ...)
    # are always fine. The danger is a function that LOOKS like a normal
    # read but secretly performs a write when called -- something the
    # database administrator (not us) set up on the target database.
    # Since we can't inspect what every possible function actually
    # does, we default to refusing anything we don't recognize by name.
    for func in statement.find_all(exp.Anonymous):
        _reject_unless_allowed(func)

    # Check 7: does it build a huge string out of nothing? (see
    # MAX_GENERATED_LENGTH above.)
    for func in statement.find_all(exp.Repeat, exp.Pad):
        _reject_unless_short(func)

    # All checks passed. One last adjustment: if the query doesn't
    # already limit how many rows it returns, add that limit ourselves.
    if not statement.args.get("limit"):
        statement = statement.limit(DEFAULT_LIMIT)

    return statement.sql(dialect="postgres")


def _reject_unless_allowed(func: exp.Anonymous) -> None:
    """Raises QueryRejected unless `func` is an unqualified call to a name
    in ALLOWED_ANONYMOUS_FUNCTIONS. A schema-qualified call (public.age,
    parsed as a Dot whose right side is the call) is refused even for an
    allowed name: the allowlist vouches for the builtin, not for a
    look-alike someone created in another schema. So is a quoted name
    ("age"): quoting makes Postgres match the case exactly, and sqlglot
    writes it back as "AGE", which only a user's function can be named."""
    if (func.name or "").lower() not in ALLOWED_ANONYMOUS_FUNCTIONS:
        raise QueryRejected(f"function '{func.name}' is not on the allowlist")
    if isinstance(func.this, exp.Identifier) and func.this.quoted:
        raise QueryRejected(
            f"function '\"{func.name}\"' is quoted: call an allowed builtin without quotes"
        )
    parent = func.parent
    if isinstance(parent, exp.Dot) and parent.expression is func:
        qualified_name = parent.sql(dialect="postgres").split("(", 1)[0]
        raise QueryRejected(
            f"function '{qualified_name}' is schema-qualified: "
            "call an allowed builtin without a schema"
        )


def _reject_unless_short(func: exp.Repeat | exp.Pad) -> None:
    """Raises QueryRejected unless the length `func` builds is a
    whole-number literal of at most MAX_GENERATED_LENGTH."""
    name = (
        "repeat"
        if isinstance(func, exp.Repeat)
        else ("lpad" if func.args.get("is_left") else "rpad")
    )
    length = func.args.get("times") if isinstance(func, exp.Repeat) else func.expression
    is_short = (
        isinstance(length, exp.Literal)
        and not length.is_string
        and length.this.isdigit()
        and int(length.this) <= MAX_GENERATED_LENGTH
    )
    if not is_short:
        raise QueryRejected(
            f"{name}() may only build up to {MAX_GENERATED_LENGTH:,} characters, "
            "given as a plain number: a bigger or computed length could use up the "
            "server's memory"
        )
