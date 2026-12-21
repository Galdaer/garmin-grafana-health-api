"""
Database access for Stat Check.

garmin-grafana can store its data in InfluxDB 1.x (the default) or in
PostgreSQL (DATABASE_BACKEND=postgres). Both hold the same measurements
with the same field and tag names: in PostgreSQL each measurement is a
table with a `time` timestamptz column, one text column per tag and one
column per field. Every query the API needs is one of the functions below,
so the analysis code never sees which database is underneath.

Missing data looks the same on both: a measurement or field that doesn't
exist yet returns an empty result, never an error. Anything else that goes
wrong raises DatabaseError, which the API turns into a 502.

InfluxDB 3 is not supported: its open-source edition only answers queries
over the last 72 hours, and every analysis here needs weeks of history.
"""

import os
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

DATABASE_BACKEND = os.environ.get("DATABASE_BACKEND", "influxdb").strip().lower()
if DATABASE_BACKEND not in ("influxdb", "postgres"):
    raise RuntimeError(f"DATABASE_BACKEND must be 'influxdb' or 'postgres', not '{DATABASE_BACKEND}'")

QUERY_TIMEOUT_SECONDS = 15

INFLUXDB_URL = os.environ.get("INFLUXDB_URL", "http://influxdb:8086")
INFLUXDB_DB = os.environ.get("INFLUXDB_DB", "GarminStats")
INFLUXDB_USER = os.environ.get("INFLUXDB_USER", "")
INFLUXDB_PASSWORD = os.environ.get("INFLUXDB_PASSWORD", "")

# Same variable names and defaults as garmin-grafana's own PostgreSQL backend,
# so the values can be copied straight from its compose file.
POSTGRES_HOST = os.environ.get("POSTGRES_HOST", "postgres")
POSTGRES_PORT = int(os.environ.get("POSTGRES_PORT", "5432"))
POSTGRES_USER = os.environ.get("POSTGRES_USER", "garmin")
POSTGRES_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "")
POSTGRES_DATABASE = os.environ.get("POSTGRES_DATABASE", "garmin_stats")
POSTGRES_SSLMODE = os.environ.get("POSTGRES_SSLMODE", "prefer")

ANNOTATIONS_MEASUREMENT = "HealthAnnotations"


class DatabaseError(Exception):
    """The database couldn't be reached or rejected a query. status_code
    lets callers (and tests) treat it like an HTTP 502."""

    status_code = 502

    def __init__(self, action: str, error: Exception):
        backend = "PostgreSQL" if DATABASE_BACKEND == "postgres" else "InfluxDB"
        super().__init__(f"{backend} {action} failed: {error}")
        self.detail = str(self)


def format_time(dt: datetime) -> str:
    """RFC 3339 in UTC with a trailing Z, the form InfluxDB returns."""
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# InfluxDB 1.x
# ---------------------------------------------------------------------------

_INFLUX_PARAMS = {"db": INFLUXDB_DB}
if INFLUXDB_USER:
    _INFLUX_PARAMS.update({"u": INFLUXDB_USER, "p": INFLUXDB_PASSWORD})


def _influx_ident(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _influx_string(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _influx_duration(span: timedelta) -> str:
    return f"{int(span.total_seconds())}s"


def _parse_influx_time(value: str) -> datetime:
    # InfluxDB can return up to nine fractional digits; datetime keeps six.
    value = value.replace("Z", "+00:00")
    if "." in value:
        head, rest = value.split(".", 1)
        digits = rest[: len(rest) - 6]  # strip the "+00:00" offset
        value = f"{head}.{digits[:6].ljust(6, '0')}+00:00"
    return datetime.fromisoformat(value)


def _influx_series(query: str, epoch: Optional[str] = None) -> Optional[list]:
    params = {**_INFLUX_PARAMS, "q": query}
    if epoch:
        params["epoch"] = epoch
    try:
        resp = requests.get(
            f"{INFLUXDB_URL}/query",
            params=params,
            timeout=QUERY_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        raise DatabaseError("query", e)
    return data.get("results", [{}])[0].get("series")


def _line_escape(value: str, measurement: bool = False) -> str:
    """Line-protocol escaping for a measurement name, tag key, tag value or
    field key."""
    value = value.replace("\\", "\\\\").replace(",", "\\,").replace(" ", "\\ ")
    return value if measurement else value.replace("=", "\\=")


def _line_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f"{value}i"
    if isinstance(value, float):
        return repr(value)
    return '"' + escape_influx_string_field(str(value)) + '"'


def escape_influx_string_field(value: str) -> str:
    """Line-protocol string field values need backslash and double-quote
    escaping - unescaped user text like 'started "keto" diet' would
    otherwise silently truncate or corrupt the write."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


class _InfluxBackend:
    def daily_mean(self, measurement, field, days, offset_days, bucket_tz, tags=None):
        if offset_days > 0:
            where = f"time > now()-{days + offset_days}d AND time < now()-{offset_days}d"
        else:
            where = f"time > now()-{days}d"
        for key, value in (tags or {}).items():
            where += f" AND {_influx_ident(key)} = {_influx_string(value)}"
        # GROUP BY time(1d) buckets in UTC unless tz() is given. Values
        # stored at a literal UTC midnight are bucketed in UTC on purpose.
        tz_clause = "" if bucket_tz == "UTC" else f" tz({_influx_string(bucket_tz)})"
        series = _influx_series(
            f"SELECT mean({_influx_ident(field)}) FROM {_influx_ident(measurement)} "
            f"WHERE {where} GROUP BY time(1d) fill(null){tz_clause}"
        )
        if not series:
            return []
        # With tz() the bucket timestamps carry the local offset, so the
        # first ten characters are the local calendar date.
        return [(t[:10], v) for t, v in series[0]["values"] if v is not None]

    def series(self, measurement, field, since=None, min_value=None, tag=None, descending=False, limit=None):
        conditions = []
        if since is not None:
            conditions.append(f"time > now()-{_influx_duration(since)}")
        if min_value is not None:
            conditions.append(f"{_influx_ident(field)} >= {min_value}")
        if tag is not None:
            conditions.append(f"{_influx_ident(tag[0])} = {_influx_string(tag[1])}")
        query = f"SELECT {_influx_ident(field)} FROM {_influx_ident(measurement)}"
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += f" ORDER BY time {'DESC' if descending else 'ASC'}"
        if limit is not None:
            query += f" LIMIT {int(limit)}"
        series = _influx_series(query)
        if not series:
            return []
        return [(_parse_influx_time(t), v) for t, v in series[0]["values"] if v is not None]

    def tag_value_exists(self, measurement, tag, value):
        series = _influx_series(
            f"SHOW TAG VALUES FROM {_influx_ident(measurement)} WITH KEY = {_influx_ident(tag)} "
            f"WHERE {_influx_ident(tag)} = {_influx_string(value)}"
        )
        return bool(series)

    def latest_tag_value(self, measurement, field, tag):
        series = _influx_series(
            f"SELECT {_influx_ident(field)}, {_influx_ident(tag)} FROM {_influx_ident(measurement)} "
            f"ORDER BY time DESC LIMIT 1"
        )
        if not series:
            return None
        columns = series[0]["columns"]
        return series[0]["values"][0][columns.index(tag)]

    def first_tag_value_since(self, measurement, field, tag, since):
        # InfluxDB returns GROUP BY tag series sorted by tag value.
        series = _influx_series(
            f"SELECT count({_influx_ident(field)}) FROM {_influx_ident(measurement)} "
            f"WHERE time > now()-{_influx_duration(since)} GROUP BY {_influx_ident(tag)}"
        )
        if not series:
            return None
        return series[0]["tags"][tag]

    def write_annotation(self, ts_ns, text, end_date=None):
        fields = f'text="{escape_influx_string_field(text)}"'
        if end_date:
            fields += f',end_date="{escape_influx_string_field(end_date)}"'
        self._write(f"{ANNOTATIONS_MEASUREMENT} {fields} {ts_ns}")

    def _write(self, lines):
        try:
            resp = requests.post(
                f"{INFLUXDB_URL}/write", params=_INFLUX_PARAMS, data=lines, timeout=QUERY_TIMEOUT_SECONDS
            )
            resp.raise_for_status()
        except requests.RequestException as e:
            raise DatabaseError("write", e)

    def update_annotation(self, ts_ns, new_ts_ns, text, end_date=None):
        # An empty end_date replaces a stored one; leaving the field out would
        # keep it. Written before the old point goes, so a failure in between
        # leaves two notes rather than none.
        fields = f'text="{escape_influx_string_field(text)}",end_date="{escape_influx_string_field(end_date or "")}"'
        self._write(f"{ANNOTATIONS_MEASUREMENT} {fields} {new_ts_ns}")
        if new_ts_ns != ts_ns:
            self.delete_point(ANNOTATIONS_MEASUREMENT, ts_ns, {})

    def get_annotation(self, ts_ns):
        return next(iter(self._annotations(f"time = {int(ts_ns)}")), None)

    def list_annotations(self, since):
        return self._annotations(f"time > now()-{_influx_duration(since)}")

    def _annotations(self, where):
        series = _influx_series(f"SELECT text, end_date FROM {ANNOTATIONS_MEASUREMENT} WHERE {where}")
        if not series:
            return []
        # By column name: notes logged before end_date existed have no such
        # field, and a series where no point has it leaves the column out.
        columns = series[0].get("columns") or ["time", "text"]
        rows = [dict(zip(columns, values)) for values in series[0]["values"]]
        return [(r["time"], r.get("text"), r.get("end_date") or None) for r in rows if r.get("text") is not None]

    def write_points(self, measurement, points):
        lines = []
        for ts_ns, tags, fields in points:
            key = _line_escape(measurement, measurement=True)
            for k in sorted(tags):
                if tags[k] not in (None, ""):
                    key += f",{_line_escape(k)}={_line_escape(str(tags[k]))}"
            values = ",".join(
                f"{_line_escape(k)}={_line_value(v)}" for k, v in fields.items() if v is not None
            )
            if values:
                lines.append(f"{key} {values} {int(ts_ns)}")
        if not lines:
            return
        try:
            resp = requests.post(
                f"{INFLUXDB_URL}/write", params=_INFLUX_PARAMS, data="\n".join(lines).encode(),
                timeout=QUERY_TIMEOUT_SECONDS,
            )
            resp.raise_for_status()
        except requests.RequestException as e:
            raise DatabaseError("write", e)

    def select_rows(self, measurement, columns, tags, since, start_ns, end_ns, descending, limit):
        conditions = [f"{_influx_ident(k)} = {_influx_string(v)}" for k, v in (tags or {}).items()]
        if since is not None:
            conditions.append(f"time > now()-{_influx_duration(since)}")
        if start_ns is not None:
            conditions.append(f"time >= {int(start_ns)}")
        if end_ns is not None:
            conditions.append(f"time <= {int(end_ns)}")
        query = f"SELECT {', '.join(map(_influx_ident, columns))} FROM {_influx_ident(measurement)}"
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += f" ORDER BY time {'DESC' if descending else 'ASC'}"
        if limit is not None:
            query += f" LIMIT {int(limit)}"
        # epoch=ns: exact integer times, so a row can be deleted by its time.
        series = _influx_series(query, epoch="ns")
        if not series:
            return []
        names = series[0]["columns"]
        return [dict(zip(["time_ns", *names[1:]], row)) for row in series[0]["values"]]

    def delete_point(self, measurement, time_ns, tags):
        conditions = [f"time = {int(time_ns)}"]
        conditions += [f"{_influx_ident(k)} = {_influx_string(v)}" for k, v in tags.items()]
        query = f"DELETE FROM {_influx_ident(measurement)} WHERE " + " AND ".join(conditions)
        try:
            resp = requests.post(
                f"{INFLUXDB_URL}/query", params={**_INFLUX_PARAMS, "q": query}, timeout=QUERY_TIMEOUT_SECONDS
            )
            resp.raise_for_status()
        except requests.RequestException as e:
            raise DatabaseError("delete", e)

    def distinct_tag_values(self, measurements, tag, since, tags):
        conditions = [f"{_influx_ident(k)} = {_influx_string(v)}" for k, v in (tags or {}).items()]
        if since is not None:
            conditions.append(f"time > now()-{_influx_duration(since)}")
        query = (
            f"SHOW TAG VALUES FROM {', '.join(map(_influx_ident, measurements))} "
            f"WITH KEY = {_influx_ident(tag)}"
        )
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        # One series per measurement.
        return sorted({v for s in _influx_series(query) or [] for _, v in s["values"]})

    def tag_summaries(self, measurement, field, tag, since):
        where = f"WHERE time > now()-{_influx_duration(since)} GROUP BY {_influx_ident(tag)}"
        f = _influx_ident(field)
        agg = _influx_series(f"SELECT count({f}), sum({f}) FROM {_influx_ident(measurement)} {where}") or []
        first = _influx_series(f"SELECT first({f}) FROM {_influx_ident(measurement)} {where}") or []
        # first() is a selector: its row's time is the first point's time.
        starts = {s["tags"][tag]: _parse_influx_time(s["values"][0][0]) for s in first}
        out = {}
        for s in agg:
            value = s["tags"][tag]
            _, count, total = s["values"][0]
            if value in starts and count:
                out[value] = (starts[value], int(count), float(total))
        return out


# ---------------------------------------------------------------------------
# PostgreSQL (garmin-grafana's DATABASE_BACKEND=postgres)
# ---------------------------------------------------------------------------


class _PostgresBackend:
    def __init__(self):
        # Imported here so InfluxDB users (and the unit tests) don't need it.
        import psycopg
        from psycopg import sql

        self.psycopg = psycopg
        self.sql = sql

    def _connect(self, autocommit=True):
        return self.psycopg.connect(
            host=POSTGRES_HOST,
            port=POSTGRES_PORT,
            user=POSTGRES_USER,
            password=POSTGRES_PASSWORD,
            dbname=POSTGRES_DATABASE,
            sslmode=POSTGRES_SSLMODE,
            connect_timeout=QUERY_TIMEOUT_SECONDS,
            autocommit=autocommit,
            # UTC session so timestamps come back unshifted; the statement
            # timeout matches the InfluxDB HTTP timeout.
            options=f"-c TimeZone=UTC -c statement_timeout={QUERY_TIMEOUT_SECONDS * 1000}",
        )

    def _run(self, query, params=(), action="query"):
        """Runs one statement on a fresh autocommit connection and returns
        its rows. For a query, a missing table or column means no data has
        been written there yet, which InfluxDB reports as an empty result
        too. For a write it's an error: nothing would have been stored."""
        psycopg = self.psycopg
        try:
            with self._connect() as conn:
                cur = conn.execute(query, params)
                return cur.fetchall() if cur.description else []
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn) as e:
            if action != "query":
                raise DatabaseError(action, e)
            return []
        except psycopg.Error as e:
            raise DatabaseError(action, e)

    def daily_mean(self, measurement, field, days, offset_days, bucket_tz, tags=None):
        sql = self.sql
        where = [sql.SQL("{} IS NOT NULL").format(sql.Identifier(field)), sql.SQL("time > now() - %(start)s")]
        params = {"tz": bucket_tz, "start": timedelta(days=days + offset_days)}
        if offset_days > 0:
            where.append(sql.SQL("time < now() - %(end)s"))
            params["end"] = timedelta(days=offset_days)
        for i, (key, value) in enumerate((tags or {}).items()):
            where.append(sql.SQL("{} = %({})s").format(sql.Identifier(key), sql.SQL(f"tag{i}")))
            params[f"tag{i}"] = value
        query = sql.SQL(
            "SELECT to_char(date_trunc('day', time AT TIME ZONE %(tz)s), 'YYYY-MM-DD') AS day, "
            "avg({field})::float8 FROM {table} WHERE {where} GROUP BY day ORDER BY day"
        ).format(field=sql.Identifier(field), table=sql.Identifier(measurement), where=sql.SQL(" AND ").join(where))
        return [(day, value) for day, value in self._run(query, params) if value is not None]

    def series(self, measurement, field, since=None, min_value=None, tag=None, descending=False, limit=None):
        sql = self.sql
        where = [sql.SQL("{} IS NOT NULL").format(sql.Identifier(field))]
        params: list = []
        if since is not None:
            where.append(sql.SQL("time > now() - %s"))
            params.append(since)
        if min_value is not None:
            where.append(sql.SQL("{} >= %s").format(sql.Identifier(field)))
            params.append(min_value)
        if tag is not None:
            where.append(sql.SQL("{} = %s").format(sql.Identifier(tag[0])))
            params.append(tag[1])
        query = sql.SQL("SELECT time, {field} FROM {table} WHERE {where} ORDER BY time {order}").format(
            field=sql.Identifier(field),
            table=sql.Identifier(measurement),
            where=sql.SQL(" AND ").join(where),
            order=sql.SQL("DESC" if descending else "ASC"),
        )
        if limit is not None:
            query = query + sql.SQL(" LIMIT %s")
            params.append(int(limit))
        return [(t, float(v)) for t, v in self._run(query, params)]

    def tag_value_exists(self, measurement, tag, value):
        sql = self.sql
        query = sql.SQL("SELECT 1 FROM {} WHERE {} = %s LIMIT 1").format(
            sql.Identifier(measurement), sql.Identifier(tag)
        )
        return bool(self._run(query, (value,)))

    def latest_tag_value(self, measurement, field, tag):
        sql = self.sql
        query = sql.SQL("SELECT {tag} FROM {table} WHERE {field} IS NOT NULL ORDER BY time DESC LIMIT 1").format(
            tag=sql.Identifier(tag), table=sql.Identifier(measurement), field=sql.Identifier(field)
        )
        rows = self._run(query)
        return rows[0][0] if rows else None

    def first_tag_value_since(self, measurement, field, tag, since):
        sql = self.sql
        query = sql.SQL(
            "SELECT {tag} FROM {table} WHERE {field} IS NOT NULL AND time > now() - %s "
            "GROUP BY {tag} ORDER BY {tag} LIMIT 1"
        ).format(tag=sql.Identifier(tag), table=sql.Identifier(measurement), field=sql.Identifier(field))
        rows = self._run(query, (since,))
        return rows[0][0] if rows else None

    def write_annotation(self, ts_ns, text, end_date=None):
        sql = self.sql
        table = sql.Identifier(ANNOTATIONS_MEASUREMENT)
        # garmin-grafana creates its tables on first write; this one is ours.
        self._run(
            sql.SQL("CREATE TABLE IF NOT EXISTS {} (time timestamptz NOT NULL, text text, end_date text)").format(table),
            action="write",
        )
        # Tables made before end_date existed get the column now.
        self._run(sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS end_date text").format(table), action="write")
        ts = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ts_ns // 1000)
        self._run(
            sql.SQL("INSERT INTO {} (time, text, end_date) VALUES (%s, %s, %s)").format(table),
            (ts, text, end_date),
            action="write",
        )

    def update_annotation(self, ts_ns, new_ts_ns, text, end_date=None):
        sql = self.sql
        table = sql.Identifier(ANNOTATIONS_MEASUREMENT)
        self._run(sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS end_date text").format(table), action="write")
        self._run(
            sql.SQL("UPDATE {} SET time = %s, text = %s, end_date = %s WHERE time = %s").format(table),
            (_ns_to_datetime(new_ts_ns), text, end_date, _ns_to_datetime(ts_ns)),
            action="write",
        )

    def get_annotation(self, ts_ns):
        return next(iter(self._annotations(self.sql.SQL("time = %s"), _ns_to_datetime(ts_ns))), None)

    def list_annotations(self, since):
        return self._annotations(self.sql.SQL("time > now() - %s"), since)

    def _annotations(self, where, value):
        sql = self.sql
        # A table made before end_date existed has no such column, and a
        # query naming it would read as "no notes at all" (see _run), so
        # ask for it only when it's there.
        has_end_date = bool(self._run(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
            "AND table_name = %s AND column_name = 'end_date'",
            (ANNOTATIONS_MEASUREMENT,),
        ))
        end_col = sql.SQL("end_date") if has_end_date else sql.SQL("NULL")
        query = sql.SQL("SELECT time, text, {} FROM {} WHERE {} ORDER BY time").format(
            end_col, sql.Identifier(ANNOTATIONS_MEASUREMENT), where
        )
        return [(format_time(t), text, end) for t, text, end in self._run(query, (value,))]

    def write_points(self, measurement, points):
        """garmin-grafana's own PostgreSQL layout, so a table created here
        and one created by garmin-grafana (or its migration script) are
        interchangeable: time timestamptz, one text column per tag (empty
        string when absent), one column per field typed by its first
        value, a unique index on time plus every tag, and the tag list in
        the table comment. Writing the same time and tags again updates
        the fields, as InfluxDB does."""
        sql = self.sql
        rows = [
            (_ns_to_datetime(ts_ns), {k: str(v) for k, v in tags.items() if v not in (None, "")},
             {k: v for k, v in fields.items() if v is not None})
            for ts_ns, tags, fields in points
        ]
        rows = [r for r in rows if r[2]]
        if not rows:
            return
        tag_names = sorted({k for _, tags, _ in rows for k in tags})
        field_types: dict[str, str] = {}
        for _, _, fields in rows:
            for k, v in fields.items():
                field_types.setdefault(k, _pg_type(v))
        table = sql.Identifier(measurement)
        try:
            with self._connect(autocommit=False) as conn:
                columns = dict(conn.execute(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = %s", (measurement,)).fetchall())
                comment = conn.execute(
                    "SELECT obj_description(to_regclass(%s), 'pg_class')", (table.as_string(conn),)
                ).fetchone()[0] or ""
                known_tags = [t for t in comment.removeprefix("tags:").split(",") if t] if comment.startswith("tags:") else []
                created = not columns
                if created:
                    conn.execute(sql.SQL("CREATE TABLE IF NOT EXISTS {} (time timestamptz NOT NULL)").format(table))
                new_tags = [t for t in tag_names if t not in known_tags]
                for tag in new_tags:
                    conn.execute(sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} text NOT NULL DEFAULT ''").format(
                        table, sql.Identifier(tag)))
                for name, want in field_types.items():
                    have = columns.get(name)
                    if have is None:
                        conn.execute(sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} {}").format(
                            table, sql.Identifier(name), sql.SQL(want)))
                    elif have == "bigint" and want == "double precision":
                        conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} TYPE double precision").format(
                            table, sql.Identifier(name)))
                all_tags = known_tags + new_tags
                index = f"{measurement}_series_key"
                has_index = conn.execute(
                    "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = %s", (index,)
                ).fetchone()
                key = sql.SQL(", ").join(map(sql.Identifier, ["time", *all_tags]))
                if created or new_tags or not has_index:
                    conn.execute(sql.SQL("DROP INDEX IF EXISTS {}").format(sql.Identifier(index)))
                    conn.execute(sql.SQL("CREATE UNIQUE INDEX {} ON {} ({})").format(sql.Identifier(index), table, key))
                    conn.execute(sql.SQL("COMMENT ON TABLE {} IS {}").format(table, sql.Literal("tags:" + ",".join(all_tags))))
                names = list(field_types)
                stmt = sql.SQL("INSERT INTO {t} ({c}) VALUES ({v}) ON CONFLICT ({k}) DO UPDATE SET {u}").format(
                    t=table,
                    c=sql.SQL(", ").join(map(sql.Identifier, ["time", *all_tags, *names])),
                    v=sql.SQL(", ").join(sql.Placeholder() * (1 + len(all_tags) + len(names))),
                    k=key,
                    # A field left out of one row keeps its stored value.
                    u=sql.SQL(", ").join(
                        sql.SQL("{0} = COALESCE(EXCLUDED.{0}, {1}.{0})").format(sql.Identifier(n), table) for n in names
                    ),
                )
                with conn.cursor() as cur:
                    cur.executemany(stmt, [
                        [ts, *(tags.get(t, "") for t in all_tags), *(fields.get(n) for n in names)]
                        for ts, tags, fields in rows
                    ])
        except self.psycopg.Error as e:
            raise DatabaseError("write", e)

    def select_rows(self, measurement, columns, tags, since, start_ns, end_ns, descending, limit):
        sql = self.sql
        where, params = [], []
        for k, v in (tags or {}).items():
            where.append(sql.SQL("{} = %s").format(sql.Identifier(k)))
            params.append(v)
        if since is not None:
            where.append(sql.SQL("time > now() - %s"))
            params.append(since)
        if start_ns is not None:
            where.append(sql.SQL("time >= %s"))
            params.append(_ns_to_datetime(start_ns))
        if end_ns is not None:
            where.append(sql.SQL("time <= %s"))
            params.append(_ns_to_datetime(end_ns))
        query = sql.SQL("SELECT time, {cols} FROM {table}").format(
            cols=sql.SQL(", ").join(map(sql.Identifier, columns)), table=sql.Identifier(measurement))
        if where:
            query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(where)
        query += sql.SQL(" ORDER BY time DESC" if descending else " ORDER BY time ASC")
        if limit is not None:
            query += sql.SQL(" LIMIT %s")
            params.append(int(limit))
        return [
            {"time_ns": _datetime_to_ns(row[0]), **{c: (v if v != "" else None) for c, v in zip(columns, row[1:])}}
            for row in self._run(query, params)
        ]

    def delete_point(self, measurement, time_ns, tags):
        sql = self.sql
        where = [sql.SQL("time = %s")]
        params = [_ns_to_datetime(time_ns)]
        for k, v in tags.items():
            where.append(sql.SQL("{} = %s").format(sql.Identifier(k)))
            params.append(v)
        query = sql.SQL("DELETE FROM {} WHERE ").format(sql.Identifier(measurement)) + sql.SQL(" AND ").join(where)
        self._run(query, params, action="delete")

    def distinct_tag_values(self, measurements, tag, since, tags):
        sql = self.sql
        values = set()
        for measurement in measurements:
            where, params = [sql.SQL("{} <> ''").format(sql.Identifier(tag))], []
            for k, v in (tags or {}).items():
                where.append(sql.SQL("{} = %s").format(sql.Identifier(k)))
                params.append(v)
            if since is not None:
                where.append(sql.SQL("time > now() - %s"))
                params.append(since)
            query = sql.SQL("SELECT DISTINCT {tag} FROM {table} WHERE ").format(
                tag=sql.Identifier(tag), table=sql.Identifier(measurement)) + sql.SQL(" AND ").join(where)
            # Each table separately: one that doesn't exist yet adds nothing.
            values.update(r[0] for r in self._run(query, params))
        return sorted(values)

    def tag_summaries(self, measurement, field, tag, since):
        sql = self.sql
        query = sql.SQL(
            "SELECT {tag}, min(time), count({field}), sum({field}) FROM {table} "
            "WHERE {field} IS NOT NULL AND time > now() - %s GROUP BY {tag}"
        ).format(tag=sql.Identifier(tag), field=sql.Identifier(field), table=sql.Identifier(measurement))
        return {
            value: (start, int(count), float(total))
            for value, start, count, total in self._run(query, (since,))
            if count
        }


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _ns_to_datetime(ts_ns: int) -> datetime:
    # PostgreSQL keeps microseconds; the rest of a nanosecond time is dropped.
    return _EPOCH + timedelta(microseconds=int(ts_ns) // 1000)


def _datetime_to_ns(dt: datetime) -> int:
    return ((dt - _EPOCH) // timedelta(microseconds=1)) * 1000


def time_to_ns(timestamp: str) -> int:
    """Nanoseconds since 1970 of a UTC timestamp as list_annotations returns
    it. InfluxDB gives up to nine decimals, more than a datetime can hold."""
    whole, _, fraction = timestamp.removesuffix("Z").partition(".")
    seconds = datetime.fromisoformat(whole).replace(tzinfo=timezone.utc) - _EPOCH
    return int(seconds.total_seconds()) * 1_000_000_000 + int(fraction[:9].ljust(9, "0"))


def _pg_type(value) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "bigint"
    if isinstance(value, float):
        return "double precision"
    return "text"


_backend = _PostgresBackend() if DATABASE_BACKEND == "postgres" else _InfluxBackend()


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------


def daily_mean(
    measurement: str,
    field: str,
    days: int,
    offset_days: int,
    bucket_tz: str,
    tags: Optional[dict[str, str]] = None,
) -> list[tuple[str, float]]:
    """Mean of `field` per calendar day in `bucket_tz`, oldest first, as
    (YYYY-MM-DD, value). Covers the `days` days ending `offset_days` days
    ago, keeping only points whose tags match `tags`. Days with no data are
    left out."""
    return _backend.daily_mean(measurement, field, days, offset_days, bucket_tz, tags)


def series(
    measurement: str,
    field: str,
    since: Optional[timedelta] = None,
    min_value: Optional[float] = None,
    tag: Optional[tuple[str, str]] = None,
    descending: bool = False,
    limit: Optional[int] = None,
) -> list[tuple[datetime, float]]:
    """Raw (UTC datetime, value) points of one field, skipping nulls.
    since limits it to the last span of time, min_value drops smaller
    values, and tag=(key, value) keeps one series such as one activity."""
    return _backend.series(measurement, field, since, min_value, tag, descending, limit)


def tag_value_exists(measurement: str, tag: str, value: str) -> bool:
    return _backend.tag_value_exists(measurement, tag, value)


def latest_tag_value(measurement: str, field: str, tag: str) -> Optional[str]:
    """The tag value (such as an ActivityID) of the most recent point that
    has `field`."""
    return _backend.latest_tag_value(measurement, field, tag)


def first_tag_value_since(measurement: str, field: str, tag: str, since: timedelta) -> Optional[str]:
    """The lowest tag value with any `field` point in the last `since`."""
    return _backend.first_tag_value_since(measurement, field, tag, since)


def write_annotation(ts_ns: int, text: str, end_date: Optional[str] = None) -> None:
    """end_date: the last day (YYYY-MM-DD, inclusive) of a note that covers a
    period, such as a holiday or a course of medication."""
    _backend.write_annotation(ts_ns, text, end_date)


def update_annotation(ts_ns: int, new_ts_ns: int, text: str, end_date: Optional[str] = None) -> None:
    """Replace the note stored at ts_ns, moving it to new_ts_ns if that differs."""
    _backend.update_annotation(ts_ns, new_ts_ns, text, end_date)


def delete_annotation(ts_ns: int) -> None:
    _backend.delete_point(ANNOTATIONS_MEASUREMENT, ts_ns, {})


def get_annotation(ts_ns: int) -> Optional[tuple[str, str, Optional[str]]]:
    """The note stored at exactly ts_ns, as in list_annotations, or None."""
    return _backend.get_annotation(ts_ns)


def list_annotations(since: timedelta) -> list[tuple[str, str, Optional[str]]]:
    """(RFC 3339 UTC timestamp, text, end_date or None) for each annotation,
    oldest first."""
    return _backend.list_annotations(since)


def write_points(measurement: str, points: list[tuple[int, dict, dict]]) -> None:
    """Write (time in ns, tags, fields) points in one batch. Writing the same
    time and tags again replaces the fields given, on both backends."""
    _backend.write_points(measurement, points)


def select_rows(
    measurement: str,
    columns: list[str],
    tags: Optional[dict[str, str]] = None,
    since: Optional[timedelta] = None,
    start_ns: Optional[int] = None,
    end_ns: Optional[int] = None,
    descending: bool = False,
    limit: Optional[int] = None,
) -> list[dict]:
    """Rows of the given field and tag columns, each with its exact time as
    time_ns (usable with delete_point), filtered by tag values and time."""
    return _backend.select_rows(measurement, columns, tags, since, start_ns, end_ns, descending, limit)


def delete_point(measurement: str, time_ns: int, tags: dict[str, str]) -> None:
    """Delete the point at exactly time_ns (as select_rows returned it) with
    these tag values."""
    _backend.delete_point(measurement, time_ns, tags)


def distinct_tag_values(
    measurements: list[str],
    tag: str,
    since: Optional[timedelta] = None,
    tags: Optional[dict[str, str]] = None,
) -> list[str]:
    """Every value of `tag` across the measurements, optionally only points
    newer than `since` and matching other tag values."""
    return _backend.distinct_tag_values(measurements, tag, since, tags)


def tag_summaries(measurement: str, field: str, tag: str, since: timedelta) -> dict[str, tuple[datetime, int, float]]:
    """Per value of `tag`: (time of its first point, count and sum of
    `field`) over the last `since`."""
    return _backend.tag_summaries(measurement, field, tag, since)
