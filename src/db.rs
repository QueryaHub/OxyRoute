use futures_util::{Stream, StreamExt};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};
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

/// Default number of rows buffered per GIL acquisition when `DBQuery.chunk_size`
/// is unset (issue #271): `execute_query` used to acquire and release the GIL
/// for every single row; buffering a bounded batch first amortizes the
/// thread-local lookup and atomic GIL acquisition overhead.
const GIL_BATCH_ROWS: usize = 64;

/// Decode one buffered batch of rows into owned `PyObject`s.
///
/// Invoked by [`drain_rows_to_pyobject`] while the GIL is already held, once
/// per batch.
fn decode_pg_row_batch<'py>(
    py: Python<'py>,
    rows: &[sqlx::postgres::PgRow],
) -> PyResult<Vec<PyObject>> {
    rows.iter()
        .map(|row| -> PyResult<PyObject> {
            let d = decode_pg_row_to_dict(py, row)?;
            Ok(d.unbind().into())
        })
        .collect()
}

/// Drain a sqlx row stream into a Python list, acquiring the GIL once per
/// batch of rows instead of once per row (issue #271).
///
/// - `chunk_size = None`: rows are buffered in batches of [`GIL_BATCH_ROWS`]
///   and every decoded row is appended to a single flat list.
/// - `chunk_size = Some(c)`: the GIL batch size equals `c`, so each
///   acquisition decodes exactly one sub-list of at most `c` rows (the final
///   sub-list may be shorter). Output shape, order and chunking semantics are
///   identical to the pre-batching per-row implementation.
///
/// Memory stays bounded: at most one batch of rows is buffered at a time —
/// the stream is not polled while a batch is being decoded, so the sqlx row
/// stream backpressures naturally.
async fn drain_rows_to_pyobject<R, S, F>(
    mut stream: S,
    chunk_size: Option<usize>,
    mut decode_batch: F,
) -> PyResult<PyObject>
where
    S: Stream<Item = Result<R, sqlx::Error>> + Unpin,
    F: FnMut(Python<'_>, &[R]) -> PyResult<Vec<PyObject>>,
{
    let out = Python::with_gil(|py| PyList::empty(py).unbind());
    let batch_sz = chunk_size.unwrap_or(GIL_BATCH_ROWS);
    let mut rows: Vec<R> = Vec::with_capacity(batch_sz);

    loop {
        rows.clear();
        // Fill one batch: stop polling once full (backpressure) or on stream end.
        loop {
            match stream.next().await {
                Some(Ok(row)) => rows.push(row),
                Some(Err(e)) => {
                    return Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
                        "DBQuery streaming failed: {e}"
                    )));
                }
                None => break,
            }
            if rows.len() >= batch_sz {
                break;
            }
        }
        if rows.is_empty() {
            break;
        }
        // Single GIL acquisition decodes the whole buffered batch.
        Python::with_gil(|py| -> PyResult<()> {
            let decoded = decode_batch(py, &rows)?;
            if chunk_size.is_some() {
                // Batch size == chunk size, so each batch is exactly one
                // sub-list (possibly shorter for the final partial batch),
                // preserving the historical chunked output shape.
                let sub_list = PyList::new(py, decoded)?;
                out.bind(py).append(sub_list)?;
            } else {
                for item in decoded {
                    out.bind(py).append(item)?;
                }
            }
            Ok(())
        })?;
    }

    Ok(Python::with_gil(|py| {
        out.into_bound(py).into_any().unbind()
    }))
}

pub async fn execute_query(pool: &sqlx::PgPool, db_query: &DBQuery) -> PyResult<PyObject> {
    let q = sqlx::query(sqlx::AssertSqlSafe(db_query.query.as_str()));
    let q = Python::with_gil(|py| -> PyResult<_> {
        let mut q = q;
        let args_tuple = db_query.args.bind(py).downcast::<PyTuple>().map_err(|e| {
            pyo3::exceptions::PyTypeError::new_err(format!("Expected args to be a tuple: {}", e))
        })?;

        for arg in args_tuple.iter() {
            if arg.is_none() {
                let opt: Option<String> = None;
                q = q.bind(opt);
            } else if let Ok(b) = arg.downcast::<PyBool>() {
                q = q.bind(b.is_true());
            } else if let Ok(i) = arg.downcast::<PyInt>() {
                q = q.bind(i.extract::<i64>()?);
            } else if let Ok(f) = arg.downcast::<PyFloat>() {
                q = q.bind(f.extract::<f64>()?);
            } else if let Ok(s) = arg.downcast::<PyString>() {
                // We need to own the string since q will be moved outside
                q = q.bind(s.to_str()?.to_string());
            } else {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "Unsupported DBQuery argument type: {}",
                    arg.get_type()
                )));
            }
        }
        Ok(q)
    })?;

    let stream = q.fetch(pool);
    drain_rows_to_pyobject(stream, db_query.chunk_size, decode_pg_row_batch).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use futures_util::stream;
    use std::cell::RefCell;
    use std::rc::Rc;

    /// Drive a future to completion on a current-thread tokio runtime.
    /// `tokio` (`rt` + `rt-multi-thread`) is already a normal dependency, so
    /// this avoids adding a dev-dependency just for `#[tokio::test]`. The row
    /// streams used below are already-ready, so no IO/time driver is needed.
    fn run_async<F: std::future::Future>(fut: F) -> F::Output {
        tokio::runtime::Builder::new_current_thread()
            .build()
            .unwrap()
            .block_on(fut)
    }

    /// Build an already-ready stream over `Result<i64, sqlx::Error>` items.
    fn i64_stream(
        items: Vec<Result<i64, sqlx::Error>>,
    ) -> impl Stream<Item = Result<i64, sqlx::Error>> + Unpin {
        stream::iter(items)
    }

    fn ok_rows(n: i64) -> Vec<Result<i64, sqlx::Error>> {
        (0..n).map(Ok).collect()
    }

    /// Test decoder: logs the size of each batch handed to it (one log entry
    /// per GIL acquisition) and stringifies every row.
    fn string_decoder(
        py: Python<'_>,
        rows: &[i64],
        log: &Rc<RefCell<Vec<usize>>>,
    ) -> PyResult<Vec<PyObject>> {
        log.borrow_mut().push(rows.len());
        rows.iter()
            .map(|r| -> PyResult<PyObject> {
                Ok(r.to_string().into_pyobject(py)?.into_any().unbind())
            })
            .collect()
    }

    fn expected_batches(total: usize, batch: usize) -> Vec<usize> {
        let mut out = Vec::new();
        let mut remaining = total;
        while remaining > 0 {
            let take = remaining.min(batch);
            out.push(take);
            remaining -= take;
        }
        out
    }

    /// Non-chunked: every row lands in one flat list, in order, and rows are
    /// decoded in batches of `GIL_BATCH_ROWS` (one GIL acquisition per batch).
    #[test]
    fn drain_flat_preserves_order_and_batches_gil_acquisitions() {
        let log = Rc::new(RefCell::new(Vec::new()));
        let obj = run_async(async {
            drain_rows_to_pyobject(
                i64_stream(ok_rows(250)),
                None,
                |py: Python<'_>, rows: &[i64]| string_decoder(py, rows, &log),
            )
            .await
            .unwrap()
        });

        Python::with_gil(|py| {
            let got: Vec<String> = obj.bind(py).extract().unwrap();
            let expected: Vec<String> = (0..250).map(|i| i.to_string()).collect();
            assert_eq!(got, expected);
        });
        assert_eq!(*log.borrow(), expected_batches(250, GIL_BATCH_ROWS));
        assert!(log.borrow().iter().all(|&n| n <= GIL_BATCH_ROWS && n > 0));
    }

    /// Chunked: sub-lists keep the historical shape (full `chunk_size` groups,
    /// short final group), each decoded in a single GIL acquisition.
    #[test]
    fn drain_chunked_preserves_sublist_shape_and_order() {
        let log = Rc::new(RefCell::new(Vec::new()));
        let obj = run_async(async {
            drain_rows_to_pyobject(
                i64_stream(ok_rows(250)),
                Some(100),
                |py: Python<'_>, rows: &[i64]| string_decoder(py, rows, &log),
            )
            .await
            .unwrap()
        });

        Python::with_gil(|py| {
            let got: Vec<Vec<String>> = obj.bind(py).extract().unwrap();
            let sizes: Vec<usize> = got.iter().map(|chunk| chunk.len()).collect();
            assert_eq!(sizes, vec![100, 100, 50]);
            let expected: Vec<Vec<String>> = (0..250_i64)
                .map(|i| i.to_string())
                .collect::<Vec<_>>()
                .chunks(100)
                .map(|c| c.to_vec())
                .collect();
            assert_eq!(got, expected);
        });
        // Batch size == chunk size, so one acquisition per sub-list.
        assert_eq!(*log.borrow(), vec![100, 100, 50]);
    }

    /// Exact multiple of `chunk_size`: no trailing empty sub-list.
    #[test]
    fn drain_chunked_exact_multiple_has_no_empty_tail() {
        let obj = run_async(async {
            drain_rows_to_pyobject(
                i64_stream(ok_rows(200)),
                Some(100),
                |py: Python<'_>, rows: &[i64]| {
                    string_decoder(py, rows, &Rc::new(RefCell::new(Vec::new())))
                },
            )
            .await
            .unwrap()
        });
        Python::with_gil(|py| {
            let got: Vec<Vec<String>> = obj.bind(py).extract().unwrap();
            assert_eq!(got.len(), 2);
            assert_eq!(got[0].len(), 100);
            assert_eq!(got[1].len(), 100);
            assert_eq!(got[0][0], "0");
            assert_eq!(got[1][99], "199");
        });
    }

    /// Fewer rows than `chunk_size`: exactly one short sub-list.
    #[test]
    fn drain_chunked_short_tail_is_single_sublist() {
        let obj = run_async(async {
            drain_rows_to_pyobject(
                i64_stream(ok_rows(3)),
                Some(10),
                |py: Python<'_>, rows: &[i64]| {
                    string_decoder(py, rows, &Rc::new(RefCell::new(Vec::new())))
                },
            )
            .await
            .unwrap()
        });
        Python::with_gil(|py| {
            let got: Vec<Vec<String>> = obj.bind(py).extract().unwrap();
            assert_eq!(got, vec![vec!["0".to_string(), "1".into(), "2".into()]]);
        });
    }

    /// Empty stream: empty outer list in both modes, decoder never called.
    #[test]
    fn drain_empty_stream_yields_empty_list() {
        let log = Rc::new(RefCell::new(Vec::new()));
        run_async(async {
            for chunk_size in [None, Some(10)] {
                let obj = drain_rows_to_pyobject(
                    i64_stream(vec![]),
                    chunk_size,
                    |py: Python<'_>, rows: &[i64]| string_decoder(py, rows, &log),
                )
                .await
                .unwrap();
                let len: usize = Python::with_gil(|py| obj.bind(py).len().unwrap());
                assert_eq!(len, 0);
            }
        });
        assert!(log.borrow().is_empty());
    }

    /// Stream error mid-flight surfaces as `PyRuntimeError` with the historical
    /// message, after the rows decoded so far are dropped.
    #[test]
    fn drain_propagates_stream_error() {
        let err = run_async(async {
            let items: Vec<Result<i64, sqlx::Error>> =
                vec![Ok(0), Ok(1), Err(sqlx::Error::Protocol("boom".to_string()))];
            drain_rows_to_pyobject(i64_stream(items), None, |py: Python<'_>, rows: &[i64]| {
                string_decoder(py, rows, &Rc::new(RefCell::new(Vec::new())))
            })
            .await
            .unwrap_err()
        });
        let msg = err.to_string();
        assert!(msg.contains("DBQuery streaming failed"));
        assert!(msg.contains("boom"));
        Python::with_gil(|py| {
            assert!(err.is_instance_of::<pyo3::exceptions::PyRuntimeError>(py));
        });
    }

    /// One-row batch boundary: `chunk_size = 1` still yields one sub-list per
    /// row (matches the pre-batching per-row behavior for that config).
    #[test]
    fn drain_chunk_size_one_matches_per_row_chunking() {
        let log = Rc::new(RefCell::new(Vec::new()));
        let obj = run_async(async {
            drain_rows_to_pyobject(
                i64_stream(ok_rows(4)),
                Some(1),
                |py: Python<'_>, rows: &[i64]| string_decoder(py, rows, &log),
            )
            .await
            .unwrap()
        });
        Python::with_gil(|py| {
            let got: Vec<Vec<String>> = obj.bind(py).extract().unwrap();
            assert_eq!(got.len(), 4);
            assert!(got.iter().all(|c| c.len() == 1));
        });
        assert_eq!(*log.borrow(), vec![1, 1, 1, 1]);
    }
}
