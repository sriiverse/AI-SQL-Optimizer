from models import TextToSqlResponse, reported_provenance
from provider_errors import log_provider_failure
from http_security import wrap_untrusted
from provider_complete import (
    CompleteError,
    SQL_EXTRACTION_FAILED,
    SQL_VALIDATION_FAILED,
    bind_request_id,
    complete_with_fallback,
    current_request_id,
    reset_request_id,
)
from safety_config import GROQ_GENERATION_MAX_TOKENS, generation_timeout_seconds
import logging
import re
import google.generativeai as genai

logger = logging.getLogger(__name__)

_SQL_STATEMENT = re.compile(r"^(?:select|with|insert|update|delete)\b", re.IGNORECASE)
_MONGO_STATEMENT = re.compile(r"^(?:db\.|\[|\{)")


def _accepted_query(query: str, dialect: str) -> bool:
    """A query extracted from the labeled or fenced response format."""
    text = query.strip()
    if not text:
        return False
    if dialect == "mongodb":
        return _MONGO_STATEMENT.match(text) is not None
    return _SQL_STATEMENT.match(text) is not None


_QUOTED = re.compile(r"('([^'\\]|\\.)*'|\"([^\"\\]|\\.)*\"|`([^`\\]|\\.)*`)")
_COMPACT_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*=\s*\S+$")
_SQL_OPERATOR = re.compile(r"^[=<>!+\-*/%.,;:|&~@^#]+$")
_SQL_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_$.:<>!=+\-*|~@^#%()[\],]+$")
_EXPLANATION_UNIT = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_PATH_ROOTS = frozenset({
    "etc", "usr", "home", "var", "tmp", "proc", "dev", "opt", "bin", "sbin",
    "windows", "users", "root", "system32",
})


def _sql_parens_balanced(text: str) -> bool:
    depth = 0
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _sql_token_ok(token: str) -> bool:
    """A SQL token. Nested calls, casts, and JSON ops are allowed. Paths are not."""
    core = token.strip(",;")
    if core == "" or re.fullmatch(r"[()[\]{}]+", core):
        return True
    if _SQL_OPERATOR.fullmatch(core):
        return True
    if _COMPACT_ASSIGNMENT.fullmatch(core):
        return False
    if ".." in core or "\\" in core or "/" in core or "://" in core:
        return False
    return _SQL_SAFE_TOKEN.fullmatch(core) is not None


def _query_lines_ok(query: str, dialect: str) -> bool:
    """Every non-empty line belongs to the statement. This is not a SQL parser."""
    saw_line = False
    for line in query.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        saw_line = True
        if dialect == "mongodb":
            if stripped.startswith("//"):
                continue
            if stripped.startswith(("db.", "[", "{", "]", "}", ")")) or "$" in stripped or stripped[:1] in "{[}]":
                continue
            return False
        if stripped.startswith(("--", "//", "/*", "*")):
            continue
        tokens = _QUOTED.sub(" ", stripped).split()
        if not tokens or any(not _sql_token_ok(token) for token in tokens):
            return False
    if dialect == "mongodb":
        return saw_line
    return saw_line and _sql_parens_balanced(_QUOTED.sub(" ", query))


def _explanation_token_ok(token: str) -> bool:
    """Allow units and CTE/window wording. Reject paths, traversal, and compact assignments."""
    bare = token.strip(".,;:()[]{}")
    if not bare:
        return True
    if _COMPACT_ASSIGNMENT.fullmatch(bare):
        return False
    if "\\" in bare or "://" in bare or ".." in bare:
        return False
    if bare.startswith(("/", "~")):
        return False
    slashes = bare.count("/")
    if slashes == 0:
        return True
    if slashes > 1:
        return False
    left, right = bare.split("/", 1)
    if not left or not right:
        return False
    if left.lower() in _PATH_ROOTS:
        return False
    return (
        _EXPLANATION_UNIT.fullmatch(left) is not None
        and _EXPLANATION_UNIT.fullmatch(right) is not None
    )


def _explanation_lines_ok(lines) -> bool:
    """Explanation lines are prose. A trailing assignment or path makes the response ambiguous."""
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        for token in _QUOTED.sub(" ", stripped).split():
            if not _explanation_token_ok(token):
                return False
    return True


_FENCE = re.compile(
    r"```(?:js|javascript|sql|mongodb)?\s*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)
_OPEN_FENCE = re.compile(r"```(?:js|javascript|sql|mongodb)?\s*\n", re.IGNORECASE)
_DEFAULT_EXPLANATION = "Generated based on your question and schema."


def _cleaned_query(raw: str) -> str:
    query = re.sub(r"```(?:js|javascript|sql|mongodb)?", "", raw, flags=re.IGNORECASE)
    return query.replace("```", "").strip()


def _valid_query(query: str, dialect: str) -> bool:
    return bool(query) and _query_lines_ok(query, dialect) and _accepted_query(query, dialect)


def _from_labeled(lines, label_at: int, dialect: str):
    """SQL:/QUERY: body. Leading prose is ignored. The statement is still validated."""
    query_lines = [lines[label_at].split(":", 1)[1]]
    explanation_lines = []
    in_explanation = False
    for line in lines[label_at + 1:]:
        if not in_explanation and line.strip().lower().startswith("explanation:"):
            in_explanation = True
            explanation_lines.append(line.split(":", 1)[1])
            continue
        if in_explanation:
            explanation_lines.append(line)
        else:
            query_lines.append(line)
    query = _cleaned_query("\n".join(query_lines))
    if not _valid_query(query, dialect):
        return None, "invalid_query"
    if not _explanation_lines_ok(explanation_lines):
        return None, "invalid_explanation"
    explanation = " ".join(part.strip() for part in explanation_lines if part.strip())
    return (query, explanation or "Query generated successfully."), None


def _extract_generated(text: str, dialect: str):
    """Return ((query, explanation), reject_reason). reject_reason is None on success."""
    if not isinstance(text, str) or not text.strip():
        return None, "empty"
    lines = text.splitlines()
    label_at = None
    for index, line in enumerate(lines):
        lowered = line.strip().lower()
        if lowered.startswith(("sql:", "query:", "mongodb:")):
            label_at = index
            break
    if label_at is not None:
        return _from_labeled(lines, label_at, dialect)

    fence = _FENCE.search(text)
    if fence is not None:
        query = _cleaned_query(fence.group(1))
        if not _valid_query(query, dialect):
            return None, "invalid_query"
        return (query, _DEFAULT_EXPLANATION), None
    if _OPEN_FENCE.search(text):
        return None, "unclosed_fence"

    query = text.strip()
    if _valid_query(query, dialect):
        return (query, _DEFAULT_EXPLANATION), None
    return None, "no_statement"


def _generation_error(explanation: str) -> TextToSqlResponse:
    return TextToSqlResponse(
        query="ERROR",
        explanation=explanation,
        **reported_provenance("error", "none"),
    )

async def generate_sql_with_gemini(schema: str, question: str, dialect: str, model: genai.GenerativeModel) -> TextToSqlResponse:
    """
    Uses a pre-initialized Google Gemini model to generate SQL/MongoDB from natural language + schema.
    Runs asynchronously to avoid blocking the FastAPI event loop.
    """
    if dialect == "mongodb":
        prompt = f"""
You are a MongoDB 5.0+ aggregation engineer.

{wrap_untrusted("schema", schema)}

{wrap_untrusted("question", question)}

Rules:
- Cover every asked lookup, filter, metric, and flag. Use only fields from the schema.
- `$graphLookup` and `$setWindowFields` are pipeline stages, never expressions. Give `$graphLookup` maxDepth.
- Correlated `$lookup` must use `let` + `pipeline` and `$$vars`. Recompute related-document metrics inside that pipeline.
- `$filter` always sets `as`. Guard `$divide` by zero and `$size`/`$avg` with `$ifNull`.
- Time windows: `$match` first; use relative offsets, not `$week`. Percentiles use `$percent_rank`.
- Implement both sides of symmetric operations. Project every computed flag.

Output (plain text, no markdown):
QUERY: <db.collection.aggregate([...])>
Explanation: <brief stage notes>
"""
    else:
        prompt = f"""
You are an expert {dialect} SQL engineer.

{wrap_untrusted("schema", schema)}

{wrap_untrusted("question", question)}

Rules:
- Answer every part of the question. Do not omit joins, filters, or calculations.
- Use only {dialect} syntax and columns from the schema.
- Prefer CTEs and window functions over correlated subqueries.
- Keep cohort filters, status filters, and requested metrics in the final SELECT.
- For sparse daily series, build a complete date spine and LEFT JOIN.
- For an N-day forecast from a rolling average, use the latest average times N.

Output (plain text, no markdown):
SQL: <the complete {dialect} query>
Explanation: <brief design notes>
"""

    timeout = generation_timeout_seconds()
    token = bind_request_id()
    try:
        try:
            text, source = await complete_with_fallback(
                prompt, model, timeout, GROQ_GENERATION_MAX_TOKENS, "generation"
            )
        except CompleteError as exc:
            return _generation_error(exc.explanation)

        try:
            extracted, reject = _extract_generated(text, dialect)
            if extracted is None:
                category = (
                    SQL_VALIDATION_FAILED
                    if reject in {"invalid_query", "invalid_explanation"}
                    else SQL_EXTRACTION_FAILED
                )
                logger.info(
                    "event=generation_extract request_id=%s source=%s dialect=%s "
                    "extracted=no reject=%s category=%s",
                    current_request_id(),
                    source,
                    dialect,
                    reject or "none",
                    category,
                )
                return _generation_error("The model response could not be read.")
            logger.info(
                "event=generation_extract request_id=%s source=%s dialect=%s "
                "extracted=yes reject=none",
                current_request_id(),
                source,
                dialect,
            )
            query_part, explanation = extracted

            # Run syntax validator for MongoDB queries
            warnings = validate_mongodb_query(query_part) if dialect == "mongodb" else []
            if warnings:
                warning_block = "\n\n⚠️ AUTO-DETECTED ISSUES:\n" + "\n".join(f"  • {w}" for w in warnings)
                explanation += warning_block

            return TextToSqlResponse(
                query=query_part,
                explanation=explanation,
                **reported_provenance(source, "none"),
            )

        except Exception as exc:
            log_provider_failure(logger, "Failed to parse generation response", exc)
            return _generation_error("The model response could not be read.")
    finally:
        reset_request_id(token)


def validate_mongodb_query(query: str) -> list[str]:
    """
    Post-generation static validator for MongoDB aggregation pipelines.
    Detects common runtime-breaking syntax errors before returning to the user.
    Returns a list of human-readable warning strings.
    """
    warnings = []

    # Check 1: $filter missing 'as' parameter ($$this misuse)
    # Robust depth-tracking approach: finds ALL $filter blocks at any nesting depth
    # and checks whether 'as' is declared before the first 'cond' within that block.
    filter_as_missing = False
    filter_depth = 0
    in_filter = False
    filter_buffer = []
    for line in query.split('\n'):
        stripped = line.strip()
        if '$filter' in stripped and not in_filter:
            in_filter = True
            filter_depth = stripped.count('{') - stripped.count('}')
            filter_buffer = [stripped]
        elif in_filter:
            filter_depth += stripped.count('{') - stripped.count('}')
            filter_buffer.append(stripped)
            if filter_depth <= 0:
                # End of this $filter block — check the collected buffer for 'as'
                block_text = ' '.join(filter_buffer)
                has_as = ('"as"' in block_text or "'as'" in block_text or
                          ' as:' in block_text or ',as:' in block_text or '{ as:' in block_text)
                has_this = '$$this' in block_text
                if has_this and not has_as:
                    filter_as_missing = True
                    break
                in_filter = False
                filter_depth = 0
                filter_buffer = []
    if filter_as_missing:
        warnings.append(
            '$filter block uses $$this without defining an "as" parameter. '
            '$$this is NOT a valid iterator variable in $filter. '
            'Add as: "elem" (or any name) and use $$elem.field in cond. '
            'This applies even when $filter is nested inside $map or $let.'
        )

    # Check 2: $dateSubtract / $dateAdd used directly as a $match value without $expr
    date_op_in_match = re.search(
        r'\$match\s*:\s*\{[^{}]*\$(gte|lte|gt|lt)\s*:\s*\{\s*\$(dateSubtract|dateAdd|subtract)\b',
        query, re.DOTALL
    )
    if date_op_in_match:
        warnings.append(
            '$dateSubtract/$dateAdd used directly in $match — wrap with $expr: '
            '{ $match: { $expr: { $gte: ["$field", { $dateSubtract: {...} }] } } }'
        )

    # Check 3: $graphLookup inside an expression context
    graphlookup_in_expr = re.search(
        r'(\$addFields|\$project|\$map|\$let)\s*:[^;]{0,500}\$graphLookup',
        query, re.DOTALL
    )
    if graphlookup_in_expr:
        warnings.append(
            '$graphLookup detected inside an expression context — it is a pipeline STAGE only. '
            'Move it to top-level or inside a $lookup sub-pipeline.'
        )

    # Check 4: $rank used where percentile semantics likely intended
    if re.search(r'["\']?\$rank["\']?\s*:', query) and \
       re.search(r'(percent|top\s*\d+\s*%|bottom\s*\d+\s*%)', query, re.IGNORECASE):
        warnings.append(
            '$rank returns an ordinal position, not a percentile (0–100%). '
            'Use $percent_rank inside $setWindowFields for true 0.0–1.0 percentile values.'
        )

    # Check 5: Truncated pipeline — mismatched brackets
    open_sq   = query.count('[')
    close_sq  = query.count(']')
    open_cu   = query.count('{')
    close_cu  = query.count('}')
    if abs(open_sq - close_sq) > 2 or abs(open_cu - close_cu) > 4:
        warnings.append(
            f'Pipeline may be truncated — brackets mismatched '
            f'([ {open_sq} vs ] {close_sq}, {{ {open_cu} vs }} {close_cu}). '
            'Consider splitting into smaller sub-queries.'
        )


    # Check 12: $setWindowFields used inside $addFields expression context (always a crash)
    # $setWindowFields is a pipeline STAGE — it cannot be a value inside $addFields
    addfields_window = False
    addfields_depth = 0
    in_addfields = False
    for line in query.split('\n'):
        stripped = line.strip()
        if '$addFields' in stripped and not in_addfields:
            in_addfields = True
            addfields_depth = stripped.count('{') - stripped.count('}')
        elif in_addfields:
            addfields_depth += stripped.count('{') - stripped.count('}')
            if '$setWindowFields' in stripped:
                addfields_window = True
                break
            if addfields_depth <= 0:
                in_addfields = False
                addfields_depth = 0
    if addfields_window:
        warnings.append(
            '$setWindowFields used inside $addFields — this is a runtime error. '
            '$setWindowFields is a pipeline stage, not an expression operator. '
            'Remove it from $addFields and place it as a standalone stage in the pipeline.'
        )

    # Check 11: Outer document field accessed directly inside $lookup sub-pipeline without let
    # Pattern: $match $expr references a "$fieldName" that looks like it comes from the outer doc
    # Heuristic: inner pipeline $match uses "$" + word that is NOT declared in a let block nearby
    lookup_blocks = re.findall(
        r'\$lookup\s*:\s*\{(.*?)\}\s*(?:,|\])',
        query, re.DOTALL
    )
    for block in lookup_blocks:
        # Find fields declared in let
        let_vars = set(re.findall(r'(\w+)\s*:\s*["\']?\$[\w.]+["\']?', 
                                   block[:block.find('pipeline')] if 'pipeline' in block else ''))
        # Find "$field" references in the pipeline section that are NOT $$vars
        pipeline_section = block[block.find('pipeline'):] if 'pipeline' in block else ''
        outer_field_refs = re.findall(r'(?<!\$)\$([a-zA-Z_]\w+(?:\.\w+)?)', pipeline_section)
        suspicious = [f for f in outer_field_refs 
                      if f not in let_vars 
                      and not f.startswith('$')
                      and len(f) > 1
                      and f not in ('expr', 'match', 'and', 'or', 'in', 'eq', 'ne', 'gt', 'lt', 
                                     'gte', 'lte', 'add', 'sum', 'avg', 'size', 'filter',
                                     'concat', 'cond', 'ifNull', 'arrayElemAt', 'map',
                                     'group', 'sort', 'lookup', 'project', 'unwind', 'limit',
                                     'ROOT', 'NOW', 'REMOVE', 'KEEP')]
        if suspicious:
            warnings.append(
                f'$lookup sub-pipeline may reference outer document field(s) without declaring them in `let`: '
                f'{list(set(suspicious))[:3]}. '
                'Inner sub-pipelines cannot access outer fields directly. '
                'Declare them in the `let` block and use $$varName inside the pipeline.'
            )
            break  # One warning is enough

    # Check 7: $divide without zero-protection ($max or $cond guard)
    # Pattern: $divide: [x, "$field"] where the denominator is not wrapped
    unguarded_divides = re.findall(r'\$divide\s*:\s*\[([^\]]{0,200})\]', query, re.DOTALL)
    for div_expr in unguarded_divides:
        has_guard = ('$max' in div_expr or '$cond' in div_expr or
                     '$ifNull' in div_expr or 'NULLIF' in div_expr.upper())
        if not has_guard and ('$' in div_expr):
            warnings.append(
                '$divide used without zero-protection on a variable denominator. '
                'Wrap as: $cond: [{ $eq: [denom, 0] }, 0, { $divide: [num, denom] }] '
                'or $divide: [num, { $max: [denom, 1] }]'
            )
            break  # Warn once

    # Check 8: $size on a field without $ifNull guard
    # Pattern: "$size": "$field_name" (direct, no $ifNull wrapping)
    raw_size = re.search(r'["\']?\$size["\']?\s*:\s*["\$][a-zA-Z_]', query)
    if raw_size:
        warnings.append(
            '$size called directly on a field reference without $ifNull — if the field is null or '
            'missing this will throw a runtime error. Use: $size: { $ifNull: ["$field", []] }'
        )

    # Check 9: $indexOfArray result used directly as $arrayElemAt index without -1 guard
    if '$indexOfArray' in query and '$arrayElemAt' in query:
        # Check if there is no $ne or $cond between them as a guard
        if not re.search(r'\$indexOfArray.{0,200}\$ne.{0,50}-1', query, re.DOTALL):
            warnings.append(
                '$indexOfArray result may be passed to $arrayElemAt without a -1 guard. '
                'When the element is not found, $indexOfArray returns -1, making $arrayElemAt '
                'return the last element. Guard with: $cond: [{ $ne: [idx, -1] }, { $arrayElemAt: [arr, idx] }, null]'
            )

    # Check 10: $week used for sliding time-window grouping (not calendar-aware use)
    if re.search(r'\$week\b', query) and re.search(r'(last\s*\d+\s*week|week.*window|rolling)', query, re.IGNORECASE):
        warnings.append(
            '$week returns an ISO calendar week number (1–52), not a relative sliding window offset. '
            'For rolling N-week windows use: $floor: { $divide: [{ $subtract: ["$$NOW", "$date"] }, 604800000] } '
            'to get week offset (0 = current week, 1 = last week, etc.)'
        )

    return warnings


def _extract_first_collection(schema: str) -> str:
    """
    Attempts to extract the first collection/table name from a schema string.
    Works for both JSON sample schemas and SQL DDL.
    """
    # Look for db.<collection> pattern
    mongo_match = re.search(r'//\s*[Cc]ollection:\s*(\w+)', schema)
    if mongo_match:
        return mongo_match.group(1)

    # Look for CREATE TABLE <name>
    sql_match = re.search(r'CREATE\s+TABLE\s+(\w+)', schema, re.IGNORECASE)
    if sql_match:
        return sql_match.group(1)

    return "collection"


def generate_sql_demo(schema: str, question: str) -> TextToSqlResponse:
    """
    Fallback SQL demo — pattern-matches intent and returns a realistic query.
    Note: AI was unavailable; this is a demonstration query only.
    """
    q = question.lower()
    table = _extract_first_collection(schema)

    if "sales" in q or "revenue" in q:
        generated_sql = f"SELECT SUM(amount) AS total_revenue FROM {table} WHERE date > NOW() - INTERVAL '30 days';"
        explanation = f"[Demo Mode — AI unavailable] Aggregated revenue from '{table}' for the last 30 days."

    elif "join" in q or "orders" in q:
        generated_sql = f"""SELECT u.name, COUNT(o.id) AS order_count
FROM users u
JOIN orders o ON u.id = o.user_id
GROUP BY u.name
ORDER BY order_count DESC;"""
        explanation = "[Demo Mode — AI unavailable] Joined users and orders to count orders per user."

    elif "analytics" in q or "performance" in q:
        generated_sql = f"""WITH Stats AS (
    SELECT
        region,
        category,
        SUM(amount)      AS total_revenue,
        AVG(latency_ms)  AS avg_latency
    FROM {table}
    WHERE created_at >= NOW() - INTERVAL '24 hours'
    GROUP BY region, category
)
SELECT * FROM Stats
WHERE total_revenue > 10000
ORDER BY avg_latency ASC;"""
        explanation = "[Demo Mode — AI unavailable] CTE aggregating revenue and latency by region and category."

    else:
        generated_sql = f"SELECT * FROM {table} LIMIT 100;"
        explanation = f"[Demo Mode — AI unavailable] Basic query against '{table}'. Provide your schema and question to get an AI-generated query."

    return TextToSqlResponse(
        query=generated_sql.strip(),
        explanation=explanation,
        **reported_provenance("demo", "none"),
    )


def generate_mongodb_demo(schema: str, question: str) -> TextToSqlResponse:
    """
    Fallback MongoDB demo — pattern-matches intent and returns a realistic pipeline.
    Uses the actual collection name extracted from the schema where possible.
    Note: AI was unavailable; this is a demonstration pipeline only.
    """
    q = question.lower()
    collection = _extract_first_collection(schema)

    if any(k in q for k in ["last", "recent", "today", "week", "month", "days"]):
        pipeline = f'''db.{collection}.aggregate([
  // Step 1: Filter to recent documents (leverages date index)
  {{ $match: {{
      created_at: {{ $gte: new Date(Date.now() - 30 * 24 * 60 * 60 * 1000) }}
  }}}},
  // Step 2: Group and aggregate
  {{ $group: {{
      _id: "$category",
      total: {{ $sum: "$amount" }},
      count: {{ $sum: 1 }}
  }}}},
  // Step 3: Sort descending
  {{ $sort: {{ total: -1 }} }},
  {{ $limit: 10 }}
])'''
        explanation = f"[Demo Mode — AI unavailable] Filtered '{collection}' to last 30 days, grouped by category, sorted by total descending."

    elif any(k in q for k in ["join", "lookup", "related", "belongs"]):
        pipeline = f'''db.{collection}.aggregate([
  {{ $match: {{ status: "active" }} }},
  {{ $lookup: {{
      from: "related_collection",
      let: {{ ref_id: "$_id" }},
      pipeline: [
        {{ $match: {{ $expr: {{ $eq: ["$parent_id", "$$ref_id"] }} }} }},
        {{ $sort: {{ created_at: -1 }} }},
        {{ $limit: 5 }}
      ],
      as: "related_docs"
  }}}},
  {{ $match: {{ "related_docs.0": {{ $exists: true }} }} }},
  {{ $project: {{ name: 1, status: 1, related_docs: 1 }} }}
])'''
        explanation = f"[Demo Mode — AI unavailable] Looked up related documents for active '{collection}' records using correlated $lookup sub-pipeline."

    elif any(k in q for k in ["group", "count", "sum", "average", "avg", "total"]):
        pipeline = f'''db.{collection}.aggregate([
  {{ $match: {{ created_at: {{ $gte: new Date(Date.now() - 90 * 24 * 60 * 60 * 1000) }} }} }},
  {{ $group: {{
      _id: "$category",
      avg_value:   {{ $avg: "$value" }},
      total_count: {{ $sum: 1 }},
      total_sum:   {{ $sum: "$amount" }}
  }}}},
  {{ $match: {{ total_count: {{ $gte: 5 }} }} }},
  {{ $sort: {{ total_sum: -1 }} }}
])'''
        explanation = f"[Demo Mode — AI unavailable] Grouped '{collection}' by category, computed averages and sums, filtered groups with fewer than 5 documents."

    elif any(k in q for k in ["top", "best", "highest", "most", "rank"]):
        pipeline = f'''db.{collection}.aggregate([
  {{ $match: {{ created_at: {{ $gte: new Date(Date.now() - 7 * 24 * 60 * 60 * 1000) }} }} }},
  {{ $group: {{
      _id: "$item_id",
      interaction_count: {{ $sum: 1 }},
      unique_users: {{ $addToSet: "$user_id" }}
  }}}},
  {{ $addFields: {{ unique_user_count: {{ $size: "$unique_users" }} }} }},
  {{ $sort: {{ interaction_count: -1 }} }},
  {{ $limit: 10 }}
])'''
        explanation = f"[Demo Mode — AI unavailable] Top 10 items from '{collection}' in the last 7 days ranked by interaction count with unique user deduplication."

    else:
        pipeline = f'''db.{collection}.aggregate([
  {{ $match: {{ status: "active" }} }},
  {{ $project: {{ _id: 0, name: 1, status: 1, created_at: 1 }} }},
  {{ $limit: 100 }}
])'''
        explanation = f"[Demo Mode — AI unavailable] Basic query on '{collection}'. Provide your full schema and question to receive an AI-generated pipeline."

    return TextToSqlResponse(
        query=pipeline.strip(),
        explanation=explanation,
        **reported_provenance("demo", "none"),
    )
