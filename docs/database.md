# Database Integration & DBQuery Security

OxyRoute integrates native database query execution via `sqlx` in Rust, avoiding Python-level ORM overhead on hot data paths while preserving strict SQL injection prevention guarantees.

---

## Native DBQuery & Parameter Binding

When executing queries through `DBQuery`, all arguments must be bound using positional placeholders (`$1`, `$2`, `$3`, ...).

### Safe Parameter Binding (Recommended)

Always pass arguments as a tuple or list in `DBQuery(query, args)`:

```python
from oxyroute import App, DBQuery, Depends

app = App()

def get_user_query(email: str) -> DBQuery:
    # SAFE: $1 is parameterized and bound by sqlx at the driver level
    return DBQuery(
        "SELECT id, username, email FROM users WHERE email = $1 AND is_active = $2",
        (email, True),
    )

@app.get("/users/by-email", dependencies=[("user_data", Depends(get_user_query))])
def get_user(user_data):
    return {"user": user_data}
```

---

## SQL Injection Prevention (Important)

> [!CAUTION]
> **NEVER** use Python f-strings, `%` formatting, or string concatenation (`+`) to insert user input into SQL queries. Doing so bypasses parameterization and introduces severe SQL injection vulnerabilities.

### Vulnerable Examples (DO NOT DO THIS)

```python
# ❌ VULNERABLE TO SQL INJECTION:
email = "admin' OR 1=1; --"
query = DBQuery(f"SELECT * FROM users WHERE email = '{email}'")

# ❌ ALSO VULNERABLE:
query = DBQuery("SELECT * FROM users WHERE email = '" + email + "'")
```

### Supported Parameter Types

The native Rust executor automatically maps and type-checks the following Python types into Postgres wire formats:

| Python Type | Postgres Type |
|---|---|
| `None` | `NULL` |
| `bool` | `BOOL` |
| `int` | `INT2`, `INT4`, `INT8` (auto-selected) |
| `float` | `FLOAT4`, `FLOAT8` |
| `str` | `TEXT`, `VARCHAR`, `CHAR` |
| `bytes` / `bytearray` | `BYTEA` |
| `dict` / `list` | `JSON`, `JSONB` (serialized with `json` semantics) |
| `datetime.datetime` (naive) | `TIMESTAMP` |
| `datetime.datetime` (aware) | `TIMESTAMPTZ` (converted to UTC) |
| `datetime.date` | `DATE` |
| `uuid.UUID` | `UUID` |

Type matching uses `isinstance` semantics, so subclasses of the types above
(e.g. `str` enums, `int` subclasses) bind as their base type.

### Supported Result Decoding Types

Rows returned from `DBQuery` are decoded into Python `dict`s according to their Postgres column type:

| Postgres Type | Decoded Python Type / Representation |
|---|---|
| `NULL` | `None` |
| `BOOL` | `bool` |
| `INT2`, `INT4`, `INT8` | `int` |
| `FLOAT4`, `FLOAT8` | `float` |
| `NUMERIC`, `DECIMAL` | `str` (exact decimal representation) |
| `TEXT`, `VARCHAR`, `CHAR`, `NAME`, `CITEXT` | `str` |
| `JSON`, `JSONB` | `dict` / `list` / primitive |
| `UUID` | `str` (canonical UUID format) |
| `DATE`, `TIME`, `TIMETZ` | `str` (ISO-8601 date/time) |
| `TIMESTAMP`, `TIMESTAMPTZ` | `str` (ISO-8601 timestamp) |
| `BYTEA` | `bytes` |

---

## Database Connection Pool Lifecycle

Configure the Postgres pool in `on_startup` or via `app.setup_database`:

```python
@app.on_startup
async def startup():
    await app.setup_database(
        "postgresql://user:password@localhost:5432/dbname",
        max_connections=20,
        min_connections=2,        # connections kept open
        acquire_timeout_secs=10,  # give up waiting for a free connection after 10 s
        idle_timeout_secs=300,    # close connections idle for 5 minutes
        max_lifetime_secs=1800,   # recycle connections after 30 minutes
    )

@app.on_shutdown
async def shutdown():
    await app.close_database()
```

---

## Batched & Chunked Row Decoding

For large result sets, `DBQuery` streams row decoding directly from the PostgreSQL socket without accumulating unmanaged `PgRow` structs in Rust memory (issue #143).

You can also pass `chunk_size` to group rows into batches (a list of row chunks `list[list[dict]]`):

```python
# Group rows in batches of 500: [[row1, ...], [row501, ...]]
query = DBQuery("SELECT * FROM large_log_table WHERE timestamp > $1", (since,), chunk_size=500)
```

> [!NOTE]
> `chunk_size` groups rows into sub-lists for bulk processing in handlers. The complete list of chunks is materialized in memory when the query resolves.
