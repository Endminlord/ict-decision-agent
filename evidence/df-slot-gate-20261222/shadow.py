"""Process-local test adapter. Never imported by the retrieval engine."""
UNKNOWN = -1


def exact_slot(row, n):
    """Strict fixture contract for exact, complete _msearch slot counts."""
    if not isinstance(row, dict):
        return None, "malformed-slot"
    if "error" in row:
        return None, "error"
    status = row.get("status")
    if type(status) is not int or status != 200:
        return None, "bad-or-absent-status"
    if row.get("timed_out") is not False:
        return None, "timeout-or-absent-attestation"
    if row.get("terminated_early", False) is not False:
        return None, "early-termination"
    shards = row.get("_shards")
    if not isinstance(shards, dict):
        return None, "malformed-shards"
    total, ok, failed = (shards.get(k) for k in ("total", "successful", "failed"))
    if any(type(v) is not int or v < 0 for v in (total, ok, failed)) or total <= 0:
        return None, "malformed-shards"
    if failed or ok != total:
        return None, "incomplete-shards"
    hits = row.get("hits")
    count = hits.get("total") if isinstance(hits, dict) else None
    if not isinstance(count, dict) or count.get("relation") != "eq":
        return None, "missing-or-inexact-total"
    v = count.get("value")
    if type(v) is not int or not 0 <= v <= n:
        return None, "invalid-df"
    return v, "exact"


def parsed_batch(reply, size, n):
    rows = reply.get("responses") if isinstance(reply, dict) else None
    if not isinstance(rows, list) or len(rows) != size:
        # Without term IDs there is no way to align a truncated/malformed list safely.
        return [(None, "unbound-batch")] * size
    return [exact_slot(row, n) for row in rows]


def install(g, raw_request, raw_ensure, raw_weight, memo, parse_request):
    """Reuse the exact engine request builder/cache. -1 is internal to this replay."""
    cache = g["_DF_CACHE"]

    def request(*a, **kw):
        terms = parse_request(kw["raw_body"])
        result = raw_request(*a, **kw)
        index = a[1].split("/")[-2]
        parsed = parsed_batch(result, len(terms), g["_N_CACHE"][index])
        # The real count parser accepts ints. Substitute a reserved, non-DF sentinel;
        # the paired shadow weight function below must always intercept it.
        return {"responses": [{"hits": {"total": {"value": UNKNOWN if v is None else v}}}
                              for v, _ in parsed]}

    def ensure(terms, index):
        stats = raw_ensure(terms, index)
        if stats is None:
            return None
        n, _ = stats
        with g["_DF_LOCK"]:
            # The engine defaults unrequested terms beyond its cap to zero. They
            # remain unknown here and don't consume a cache slot until requested.
            counts = {t: cache.get((index, t), UNKNOWN) for t in terms}
            if not memo:
                for t in terms:
                    if cache.get((index, t)) == UNKNOWN:
                        del cache[(index, t)]
        return n, counts

    def weight(term, stats):
        return raw_weight(term, None if stats and stats[1].get(term, UNKNOWN) == UNKNOWN else stats)

    return {"http_request_json": request, "_ensure_term_dfs": ensure, "_term_idf": weight}
