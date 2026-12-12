use futures_util::StreamExt;
use pyo3::prelude::*;
use pyo3::types::{
    PyBool, PyByteArray, PyByteArrayMethods, PyBytes, PyBytesMethods, PyDate, PyDateTime, PyDict,
    PyFloat, PyInt, PyList, PyString, PyTuple,
};
use sqlx::Row;

/// Represents a parameterized database query executed natively by sqlx in Rust.
///
/// **SECURITY NOTE**: Always use positional parameter placeholders (`$1`, `$2`, ...)
/// and pass parameters in `args`. **NEVER** use Python f-strings or string concatenation
/// to construct SQL queries, as this introduces SQL injection vulnerabilities.
///
/// ### Positive Example (Safe):
/// ```python
/// query = DBQuery("SELECT id, name FROM users WHERE email = $1 AND active = $2", (email, True))
/// ```
///
/// ### Batched / Chunked Rows Example:
/// ```python
/// # Groups decoded rows into batches of 100: [[row1, row2, ...], [row101, ...]]
/// query = DBQuery("SELECT * FROM large_table", chunk_size=100)
/// ```
#[pyclass(module = "oxyroute._oxyroute")]
#[derive(Clone)]
pub struct DBQuery {
    #[pyo3(get)]
    pub query: String,
    #[pyo3(get)]
    pub args: PyObject,
    #[pyo3(get)]
    pub chunk_size: Option<usize>,
}

#[pymethods]
impl DBQuery {
    /// Construct a new parameterized database query.
    ///
    /// Parameters:
    /// - `query`: Parameterized SQL string using `$1`, `$2`, ... positional placeholders.
    /// - `args`: Tuple or list of argument values to bind safely.
    /// - `chunk_size`: Optional chunk size for grouping decoded rows into batched sub-lists. All batches are accumulated into a list upon query completion.
    #[new]
    #[pyo3(signature = (query, args=None, chunk_size=None))]
    fn new(
        py: Python<'_>,
        query: String,
        args: Option<Py<PyAny>>,
        chunk_size: Option<usize>,
    ) -> PyResult<Self> {
        let args = if let Some(a) = args {
            if let Ok(tup) = a.downcast_bound::<PyTuple>(py) {
                tup.clone().unbind().into()
            } else if let Ok(lst) = a.downcast_bound::<PyList>(py) {
                PyTuple::new(py, lst.iter())?.unbind().into()
            } else {
                return Err(pyo3::exceptions::PyTypeError::new_err(
                    "args must be a list or tuple of query parameters",
                ));
            }
        } else {
            PyTuple::empty(py).unbind().into()
        };

        if let Some(cs) = chunk_size {
            if cs == 0 {
                return Err(pyo3::exceptions::PyValueError::new_err(
                    "chunk_size must be greater than 0",
                ));
            }
        }

        Ok(Self {
            query,
            args,
            chunk_size,
        })
    }
}

fn decode_pg_row_to_dict<'py>(
    py: Python<'py>,
    row: &sqlx::postgres::PgRow,
) -> PyResult<Bound<'py, PyDict>> {
    use sqlx::{Column, TypeInfo, ValueRef};
    let d = PyDict::new(py);
    for (i, col) in row.columns().iter().enumerate() {
        let name = col.name();
        let val_ref = row.try_get_raw(i).map_err(|e| {
            pyo3::exceptions::PyValueError::new_err(format!(
                "Failed to get raw column '{}' at index {}: {}",
                name, i, e
            ))
        })?;
        if val_ref.is_null() {
            d.set_item(name, py.None())?;
            continue;
        }
        let info = col.type_info();
        let ty = info.name();

        macro_rules! decode_val {
            ($ty_dest:ty) => {
                sqlx::Decode::<'_, sqlx::Postgres>::decode(val_ref).map_err(|e| {
                    pyo3::exceptions::PyValueError::new_err(format!(
                        "Failed to decode column '{}' (type {}) as {}: {}",
                        name,
                        ty,
                        stringify!($ty_dest),
                        e
                    ))
                })?
            };
        }

        match ty {
            "BOOL" => {
                let v: bool = decode_val!(bool);
                d.set_item(name, v)?;
            }
            "INT2" => {
                let v: i16 = decode_val!(i16);
                d.set_item(name, v)?;
            }
            "INT4" => {
                let v: i32 = decode_val!(i32);
                d.set_item(name, v)?;
            }
            "INT8" => {
                let v: i64 = decode_val!(i64);
                d.set_item(name, v)?;
            }
            "FLOAT4" => {
                let v: f32 = decode_val!(f32);
                d.set_item(name, v)?;
            }
            "FLOAT8" => {
                let v: f64 = decode_val!(f64);
                d.set_item(name, v)?;
            }
            "NUMERIC" | "DECIMAL" => {
                let v: rust_decimal::Decimal = decode_val!(rust_decimal::Decimal);
                d.set_item(name, v.to_string())?;
            }
            "TEXT" | "VARCHAR" | "CHAR" | "\"CHAR\"" | "NAME" | "CITEXT" | "BPCHAR" => {
                let v: String = decode_val!(String);
                d.set_item(name, v)?;
            }
            "JSON" | "JSONB" => {
                let v: serde_json::Value = decode_val!(serde_json::Value);
                let py_v = crate::schema::json_to_py(py, &v)?;
                d.set_item(name, py_v)?;
            }
            "UUID" => {
                let v: uuid::Uuid = decode_val!(uuid::Uuid);
                d.set_item(name, v.to_string())?;
            }
            "DATE" => {
                let v: chrono::NaiveDate = decode_val!(chrono::NaiveDate);
                d.set_item(name, v.to_string())?;
            }
            "TIME" | "TIMETZ" => {
                let v: chrono::NaiveTime = decode_val!(chrono::NaiveTime);
                d.set_item(name, v.to_string())?;
            }
            "TIMESTAMP" => {
                let v: chrono::NaiveDateTime = decode_val!(chrono::NaiveDateTime);
                d.set_item(name, v.format("%Y-%m-%dT%H:%M:%S%.f").to_string())?;
            }
            "TIMESTAMPTZ" => {
                let v: chrono::DateTime<chrono::Utc> = decode_val!(chrono::DateTime<chrono::Utc>);
                d.set_item(name, v.to_rfc3339())?;
            }
            "BYTEA" => {
                let v: Vec<u8> = decode_val!(Vec<u8>);
                d.set_item(name, pyo3::types::PyBytes::new(py, &v))?;
            }
            _ => {
                // Fallback: try as string if possible
                if let Ok(v) = sqlx::Decode::<'_, sqlx::Postgres>::decode(val_ref) {
                    let s: String = v;
                    d.set_item(name, s)?;
                } else {
                    return Err(pyo3::exceptions::PyValueError::new_err(format!(
                        "Failed to decode column '{}' (unsupported Postgres type '{}')",
                        name, ty
                    )));
                }
            }
        }
    }
    Ok(d)
}

/// A Python positional argument converted into an owned Postgres bind value.
///
/// Every variant owns its data so the `Query` can be built while the GIL is held
/// and then executed after the binding closure has returned.
#[derive(Debug, PartialEq)]
enum BoundArg {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Text(String),
    Bytes(Vec<u8>),
    Json(String),
    /// Aware `datetime.datetime`, bound as `TIMESTAMPTZ`.
    Timestamp(chrono::DateTime<chrono::Utc>),
    /// Naive `datetime.datetime`, bound as `TIMESTAMP`.
    NaiveTimestamp(chrono::NaiveDateTime),
    /// `datetime.date`, bound as `DATE`.
    Date(chrono::NaiveDate),
    Uuid(uuid::Uuid),
}

/// Convert a single Python argument into an owned bind value for sqlx.
///
/// Type checks use `isinstance` semantics so subclasses are accepted. Ordering matters:
/// `bool` is matched before `int` (bool subclasses int) and `datetime.datetime` before
/// `datetime.date` (datetime subclasses date).
fn bind_py_arg(arg: &Bound<'_, PyAny>) -> PyResult<BoundArg> {
    let py = arg.py();
    if arg.is_none() {
        return Ok(BoundArg::Null);
    }
    if let Ok(b) = arg.downcast::<PyBool>() {
        return Ok(BoundArg::Bool(b.is_true()));
    }
    if let Ok(i) = arg.downcast::<PyInt>() {
        return Ok(BoundArg::Int(i.extract::<i64>()?));
    }
    if let Ok(f) = arg.downcast::<PyFloat>() {
        return Ok(BoundArg::Float(f.extract::<f64>()?));
    }
    if let Ok(s) = arg.downcast::<PyString>() {
        return Ok(BoundArg::Text(s.to_str()?.to_string()));
    }
    if let Ok(b) = arg.downcast::<PyBytes>() {
        return Ok(BoundArg::Bytes(b.as_bytes().to_vec()));
    }
    if let Ok(ba) = arg.downcast::<PyByteArray>() {
        // SAFETY: the buffer is not resized while the borrow lives.
        return Ok(BoundArg::Bytes(unsafe { ba.as_bytes() }.to_vec()));
    }
    if arg.downcast::<PyDict>().is_ok() || arg.downcast::<PyList>().is_ok() {
        // Serialize natively (falling back to `json.dumps`) and bind as text so
        // Postgres coerces it into JSON / JSONB columns.
        let json = crate::schema::py_to_json_bytes_or_fallback(py, arg)?;
        return Ok(BoundArg::Json(String::from_utf8(json).map_err(|e| {
            pyo3::exceptions::PyValueError::new_err(format!(
                "JSON argument is not valid UTF-8: {e}"
            ))
        })?));
    }
    if arg.downcast::<PyDateTime>().is_ok() {
        // Aware datetimes bind as TIMESTAMPTZ, naive ones as TIMESTAMP.
        let iso: String = arg.call_method0("isoformat")?.extract()?;
        let aware = !arg.getattr("tzinfo")?.is_none();
        if aware {
            let dt = iso.parse::<chrono::DateTime<chrono::Utc>>().map_err(|e| {
                pyo3::exceptions::PyValueError::new_err(format!(
                    "Invalid datetime argument '{iso}': {e}"
                ))
            })?;
            return Ok(BoundArg::Timestamp(dt));
        }
        let ndt = iso.parse::<chrono::NaiveDateTime>().map_err(|e| {
            pyo3::exceptions::PyValueError::new_err(format!(
                "Invalid datetime argument '{iso}': {e}"
            ))
        })?;
        return Ok(BoundArg::NaiveTimestamp(ndt));
    }
    if arg.downcast::<PyDate>().is_ok() {
        let iso: String = arg.call_method0("isoformat")?.extract()?;
        let nd = chrono::NaiveDate::parse_from_str(&iso, "%Y-%m-%d").map_err(|e| {
            pyo3::exceptions::PyValueError::new_err(format!("Invalid date argument '{iso}': {e}"))
        })?;
        return Ok(BoundArg::Date(nd));
    }
    let uuid_cls = py.import("uuid")?.getattr("UUID")?;
    if arg.is_instance(&uuid_cls)? {
        // Mirror the decode side, which returns canonical `str(uuid)`.
        let s: String = arg.str()?.extract()?;
        let u = uuid::Uuid::parse_str(&s).map_err(|e| {
            pyo3::exceptions::PyValueError::new_err(format!("Invalid UUID argument '{s}': {e}"))
        })?;
        return Ok(BoundArg::Uuid(u));
    }
    Err(pyo3::exceptions::PyValueError::new_err(format!(
        "Unsupported DBQuery argument type: {}",
        arg.get_type()
    )))
}

pub async fn execute_query(pool: &sqlx::PgPool, db_query: &DBQuery) -> PyResult<PyObject> {
    let q = sqlx::query(sqlx::AssertSqlSafe(db_query.query.as_str()));
    let q = Python::with_gil(|py| -> PyResult<_> {
        let mut q = q;
        let args_tuple = db_query.args.bind(py).downcast::<PyTuple>().map_err(|e| {
            pyo3::exceptions::PyTypeError::new_err(format!("Expected args to be a tuple: {}", e))
        })?;

        for arg in args_tuple.iter() {
            let bound = bind_py_arg(&arg)?;
            q = match bound {
                BoundArg::Null => {
                    let opt: Option<String> = None;
                    q.bind(opt)
                }
                BoundArg::Bool(b) => q.bind(b),
                BoundArg::Int(i) => q.bind(i),
                BoundArg::Float(f) => q.bind(f),
                BoundArg::Text(s) => q.bind(s),
                BoundArg::Bytes(b) => q.bind(b),
                BoundArg::Json(j) => q.bind(j),
                BoundArg::Timestamp(dt) => q.bind(dt),
                BoundArg::NaiveTimestamp(ndt) => q.bind(ndt),
                BoundArg::Date(nd) => q.bind(nd),
                BoundArg::Uuid(u) => q.bind(u),
            };
        }
        Ok(q)
    })?;

    let mut stream = q.fetch(pool);

    if let Some(chunk_sz) = db_query.chunk_size {
        let chunks = Python::with_gil(|py| PyList::empty(py).unbind());
        let mut current_chunk: Vec<PyObject> = Vec::with_capacity(chunk_sz);

        while let Some(row_res) = stream.next().await {
            let row = match row_res {
                Ok(r) => r,
                Err(e) => {
                    return Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
                        "DBQuery streaming failed: {e}"
                    )));
                }
            };
            let dict_obj = Python::with_gil(|py| -> PyResult<PyObject> {
                let d = decode_pg_row_to_dict(py, &row)?;
                Ok(d.unbind().into())
            })?;
            current_chunk.push(dict_obj);
            if current_chunk.len() >= chunk_sz {
                Python::with_gil(|py| -> PyResult<()> {
                    let chunk_list = PyList::new(py, current_chunk.drain(..))?;
                    chunks.bind(py).append(chunk_list)?;
                    Ok(())
                })?;
            }
        }
        if !current_chunk.is_empty() {
            Python::with_gil(|py| -> PyResult<()> {
                let chunk_list = PyList::new(py, current_chunk.drain(..))?;
                chunks.bind(py).append(chunk_list)?;
                Ok(())
            })?;
        }
        Ok(Python::with_gil(|py| {
            chunks.into_bound(py).into_any().unbind()
        }))
    } else {
        let out = Python::with_gil(|py| PyList::empty(py).unbind());
        while let Some(row_res) = stream.next().await {
            let row = match row_res {
                Ok(r) => r,
                Err(e) => {
                    return Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
                        "DBQuery streaming failed: {e}"
                    )));
                }
            };
            Python::with_gil(|py| -> PyResult<()> {
                let d = decode_pg_row_to_dict(py, &row)?;
                out.bind(py).append(d)?;
                Ok(())
            })?;
        }
        Ok(Python::with_gil(|py| {
            out.into_bound(py).into_any().unbind()
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::{bind_py_arg, BoundArg};
    use pyo3::ffi::c_str;
    use pyo3::types::{
        IntoPyDict, PyAnyMethods, PyBool, PyByteArray, PyBytes, PyDict, PyDictMethods, PyFloat,
        PyInt, PyList, PyString,
    };
    use pyo3::Python;

    #[test]
    fn bind_py_arg_primitives() {
        Python::with_gil(|py| -> pyo3::PyResult<()> {
            let none = py.None().into_bound(py);
            assert_eq!(bind_py_arg(none.as_any())?, BoundArg::Null);
            assert_eq!(
                bind_py_arg(PyBool::new(py, true).as_any())?,
                BoundArg::Bool(true)
            );
            assert_eq!(
                bind_py_arg(PyBool::new(py, false).as_any())?,
                BoundArg::Bool(false)
            );
            assert_eq!(
                bind_py_arg(PyInt::new(py, -42).as_any())?,
                BoundArg::Int(-42)
            );
            assert_eq!(
                bind_py_arg(PyFloat::new(py, 1.5).as_any())?,
                BoundArg::Float(1.5)
            );
            assert_eq!(
                bind_py_arg(PyString::new(py, "hi").as_any())?,
                BoundArg::Text("hi".into())
            );
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn bind_py_arg_subclasses() {
        Python::with_gil(|py| -> pyo3::PyResult<()> {
            // bool subclasses int: `True` must bind as Bool, never as Int
            // (bool itself is not subclassable in CPython, so the primitives
            // test covers plain True/False and this covers int subclasses).
            assert_eq!(
                bind_py_arg(PyBool::new(py, true).as_any())?,
                BoundArg::Bool(true)
            );

            let int_cls = py.eval(c_str!("type('IntSub', (int,), {})"), None, None)?;
            let int_sub = int_cls.call1((7,))?;
            assert_eq!(bind_py_arg(&int_sub)?, BoundArg::Int(7));

            let str_cls = py.eval(c_str!("type('StrSub', (str,), {})"), None, None)?;
            let str_sub = str_cls.call1(("s",))?;
            assert_eq!(bind_py_arg(&str_sub)?, BoundArg::Text("s".into()));
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn bind_py_arg_bytes() {
        Python::with_gil(|py| -> pyo3::PyResult<()> {
            assert_eq!(
                bind_py_arg(PyBytes::new(py, b"\x00ab").as_any())?,
                BoundArg::Bytes(vec![0, b'a', b'b'])
            );
            assert_eq!(
                bind_py_arg(PyByteArray::new(py, b"xy").as_any())?,
                BoundArg::Bytes(vec![b'x', b'y'])
            );
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn bind_py_arg_json() {
        Python::with_gil(|py| -> pyo3::PyResult<()> {
            let d = PyDict::new(py);
            d.set_item("a", 1)?;
            d.set_item("b", true)?;
            assert_eq!(
                bind_py_arg(d.as_any())?,
                BoundArg::Json("{\"a\": 1, \"b\": true}".into())
            );

            let l = PyList::new(py, [1i64, 2i64, 3i64])?;
            assert_eq!(bind_py_arg(l.as_any())?, BoundArg::Json("[1, 2, 3]".into()));

            // Nested structures serialize recursively
            let nested = py.eval(c_str!("{'x': [1, {'y': None}], 'z': 2.5}"), None, None)?;
            assert_eq!(
                bind_py_arg(&nested)?,
                BoundArg::Json("{\"x\": [1, {\"y\": null}], \"z\": 2.5}".into())
            );
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn bind_py_arg_datetimes() {
        Python::with_gil(|py| -> pyo3::PyResult<()> {
            let dt_mod = py.import("datetime")?;
            let dt_cls = dt_mod.getattr("datetime")?;
            let date_cls = dt_mod.getattr("date")?;
            let nd = chrono::NaiveDate::from_ymd_opt(2024, 1, 1)
                .unwrap()
                .and_hms_opt(12, 30, 45)
                .unwrap();

            // Naive datetime -> TIMESTAMP
            let naive = dt_cls.call1((2024, 1, 1, 12, 30, 45))?;
            assert_eq!(bind_py_arg(&naive)?, BoundArg::NaiveTimestamp(nd));

            // Aware datetime (UTC) -> TIMESTAMPTZ
            let tz_utc = dt_mod.getattr("timezone")?.getattr("utc")?;
            let aware_utc = dt_cls.call1((2024, 1, 1, 12, 30, 45, 0, tz_utc))?;
            assert_eq!(bind_py_arg(&aware_utc)?, BoundArg::Timestamp(nd.and_utc()));

            // Aware datetime with non-UTC offset is normalized to UTC
            let hours_kw = [("hours", 3i32)].into_py_dict(py)?;
            let td = dt_mod.getattr("timedelta")?.call((), Some(&hours_kw))?;
            let tz_plus3 = dt_mod.getattr("timezone")?.call((td,), None)?;
            let aware_plus3 = dt_cls.call1((2024, 1, 1, 15, 30, 45, 0, tz_plus3))?;
            assert_eq!(
                bind_py_arg(&aware_plus3)?,
                BoundArg::Timestamp(nd.and_utc())
            );

            // datetime must match the datetime branch, never the date branch
            let bound = bind_py_arg(&naive)?;
            assert!(!matches!(bound, BoundArg::Date(_)));

            // datetime.date -> DATE
            let d = date_cls.call1((2024, 1, 1))?;
            assert_eq!(
                bind_py_arg(&d)?,
                BoundArg::Date(chrono::NaiveDate::from_ymd_opt(2024, 1, 1).unwrap())
            );
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn bind_py_arg_uuid() {
        Python::with_gil(|py| -> pyo3::PyResult<()> {
            let uuid_cls = py.import("uuid")?.getattr("UUID")?;
            let u = uuid_cls.call1(("550e8400-e29b-41d4-a716-446655440000",))?;
            assert_eq!(
                bind_py_arg(&u)?,
                BoundArg::Uuid(
                    uuid::Uuid::parse_str("550e8400-e29b-41d4-a716-446655440000").unwrap()
                )
            );
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn bind_py_arg_unsupported_type() {
        Python::with_gil(|py| -> pyo3::PyResult<()> {
            let s = py.eval(c_str!("{1, 2}"), None, None)?; // a set
            let err = bind_py_arg(&s).unwrap_err();
            assert!(err
                .to_string()
                .contains("Unsupported DBQuery argument type"));
            Ok(())
        })
        .unwrap();
    }
}
