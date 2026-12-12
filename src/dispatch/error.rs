use pyo3::prelude::*;
use pyo3::types::{PyList, PyTuple};
use pyo3::IntoPyObjectExt;

use crate::config;
use crate::response;
use crate::state::HotSnapshot;

use super::contains_crlf;
use super::response::{map_handler_return, send_handler_map_inline};
type HttpExceptionPayload = (u16, Vec<u8>, Vec<(String, String)>);

fn oxyroute_debug() -> bool {
    config::oxyroute_debug()
}

/// Map Python `PyErr` to HTTP 500 with a JSON body (no exception text unless `OXYROUTE_DEBUG=1`).
async fn send_internal_error(
    protocol: &Py<PyAny>,
    method: &str,
    path: &str,
    err: PyErr,
) -> PyResult<PyObject> {
    let detail_opt = if oxyroute_debug() {
        let d = Python::with_gil(|_py| format!("{err}"));
        let d = if d.len() > 4000 {
            format!("{}…", &d[..4000])
        } else {
            d
        };
        log::error!(target: "oxyroute", "{method} {path} — {d}");
        Some(d)
    } else {
        log::error!(target: "oxyroute", "{method} {path}: internal error (set OXYROUTE_DEBUG=1 for detail)");
        None
    };
    let body = if let Some(d) = detail_opt {
        serde_json::json!({ "error": "internal server error", "detail": d }).to_string()
    } else {
        r#"{"error":"internal server error"}"#.to_string()
    };
    response::send_text(protocol, 500, &body, "application/json; charset=utf-8").await
}

fn http_exception_payload(py: Python<'_>, err: &PyErr) -> PyResult<Option<HttpExceptionPayload>> {
    let m = py.import("oxyroute.exceptions")?;
    let f = m.getattr("_http_exception_payload")?;
    let exc = err.value(py);
    let r = f.call1((exc,))?;
    if r.is_none() {
        return Ok(None);
    }
    let tup = r.downcast::<PyTuple>()?;
    if tup.len() != 3 {
        return Ok(None);
    }
    let status: u16 = tup.get_item(0)?.extract()?;
    let b = tup.get_item(1)?;
    let body: Vec<u8> = b.extract()?;
    let h = tup.get_item(2)?;
    let list = h.downcast::<PyList>()?;
    let mut headers = Vec::new();
    for i in 0..list.len() {
        let item = list.get_item(i)?;
        let pair = item.downcast::<PyTuple>()?;
        let k: String = pair.get_item(0)?.extract()?;
        let v: String = pair.get_item(1)?.extract()?;
        if contains_crlf(&k) || contains_crlf(&v) {
            return Ok(None);
        }
        headers.push((k, v));
    }
    Ok(Some((status, body, headers)))
}

fn ensure_http_exception_content_type(headers: &mut Vec<(String, String)>) {
    let has_ct = headers
        .iter()
        .any(|(k, _)| k.eq_ignore_ascii_case("content-type"));
    if !has_ct {
        headers.insert(
            0,
            (
                "content-type".to_string(),
                "application/json; charset=utf-8".to_string(),
            ),
        );
    }
}

/// If ``err`` is :class:`oxyroute.exceptions.HTTPException`, send status/body/headers; else ``None``.
async fn try_http_exception(protocol: &Py<PyAny>, err: &PyErr) -> PyResult<Option<PyObject>> {
    let payload: Option<HttpExceptionPayload> =
        Python::with_gil(|py| http_exception_payload(py, err))?;
    let Some((st, body, mut headers)) = payload else {
        return Ok(None);
    };
    ensure_http_exception_content_type(&mut headers);
    let out = response::send_with_headers(protocol, st, &body, headers).await?;
    Ok(Some(out))
}

fn try_http_exception_sync(py: Python<'_>, protocol: &Py<PyAny>, err: &PyErr) -> PyResult<bool> {
    let Some((st, body, mut headers)) = http_exception_payload(py, err)? else {
        return Ok(false);
    };
    ensure_http_exception_content_type(&mut headers);
    response::send_with_headers_sync(py, protocol, st, &body, headers)?;
    Ok(true)
}

fn send_internal_error_sync(
    py: Python<'_>,
    protocol: &Py<PyAny>,
    method: &str,
    path: &str,
    err: PyErr,
) -> PyResult<()> {
    let detail_opt = if oxyroute_debug() {
        let d = format!("{err}");
        let d = if d.len() > 4000 {
            format!("{}…", &d[..4000])
        } else {
            d
        };
        log::error!(target: "oxyroute", "{method} {path} — {d}");
        Some(d)
    } else {
        log::error!(target: "oxyroute", "{method} {path}: internal error (set OXYROUTE_DEBUG=1 for detail)");
        None
    };
    let body = if let Some(d) = detail_opt {
        serde_json::json!({ "error": "internal server error", "detail": d }).to_string()
    } else {
        r#"{"error":"internal server error"}"#.to_string()
    };
    response::send_text_sync(py, protocol, 500, &body, "application/json; charset=utf-8")
}

pub(crate) fn send_python_error_sync(
    py: Python<'_>,
    protocol: &Py<PyAny>,
    method: &str,
    path: &str,
    err: PyErr,
    scope: Option<&pyo3::Bound<'_, PyAny>>,
    snapshot: Option<&HotSnapshot>,
) -> PyResult<()> {
    if let (Some(sc), Some(snap)) = (scope, snapshot) {
        for (exc_type, handler, is_async) in snap.exception_handlers.iter().rev() {
            if let Ok(exc_obj) = err.clone_ref(py).into_bound_py_any(py) {
                if exc_obj.is_instance(exc_type.bind(py)).unwrap_or(false) {
                    if *is_async {
                        log::error!(
                            "Async exception handler cannot be called in sync route fallback: {}",
                            method
                        );
                        continue;
                    }
                    let exc_obj_any = exc_obj.clone().into_any();
                    if let Ok(res) = handler.bind(py).call1((sc.clone(), exc_obj_any)) {
                        match map_handler_return(py, &res.clone().unbind()) {
                            Ok(mapped) => {
                                return send_handler_map_inline(
                                    py,
                                    protocol,
                                    method == "HEAD",
                                    mapped,
                                )
                            }
                            Err(e) => {
                                log::error!(
                                    "Exception handler returned invalid type or map failed: {:?}",
                                    e
                                );
                            }
                        }
                    }
                }
            }
        }
    }
    if try_http_exception_sync(py, protocol, &err)? {
        return Ok(());
    }
    send_internal_error_sync(py, protocol, method, path, err)
}

/// Like [`send_internal_error`], but maps :class:`HTTPException` to its status and body.
pub(crate) async fn send_python_error(
    protocol: &Py<PyAny>,
    method: &str,
    path: &str,
    err: PyErr,
    scope: Option<&Py<PyAny>>,
    snapshot: Option<&HotSnapshot>,
) -> PyResult<PyObject> {
    if let (Some(sc), Some(snap)) = (scope, snapshot) {
        let coro_or_res = Python::with_gil(|py| -> PyResult<Option<(Py<PyAny>, bool)>> {
            for (exc_type, handler, is_async) in snap.exception_handlers.iter().rev() {
                if let Ok(exc_obj) = err.clone_ref(py).into_bound_py_any(py) {
                    if exc_obj.is_instance(exc_type.bind(py)).unwrap_or(false) {
                        let exc_obj_any = exc_obj.clone().into_any();
                        if let Ok(res) = handler.bind(py).call1((sc.bind(py).clone(), exc_obj_any))
                        {
                            return Ok(Some((res.unbind(), *is_async)));
                        }
                    }
                }
            }
            Ok(None)
        });

        if let Ok(Some((res_py, is_async))) = coro_or_res {
            let final_res = if is_async {
                let fut = Python::with_gil(|py| {
                    pyo3_async_runtimes::tokio::into_future(res_py.bind(py).clone())
                });
                if let Ok(f) = fut {
                    match f.await {
                        Ok(x) => x,
                        Err(e) => return send_internal_error(protocol, method, path, e).await,
                    }
                } else {
                    res_py
                }
            } else {
                res_py
            };

            let mapped_res = Python::with_gil(|py| map_handler_return(py, &final_res));
            if let Ok(mapped) = mapped_res {
                let res = Python::with_gil(|py| {
                    send_handler_map_inline(py, protocol, method == "HEAD", mapped)
                });
                if res.is_ok() {
                    return Ok(Python::with_gil(|py| py.None()));
                }
            } else {
                log::error!(
                    "Async exception handler returned invalid type or map failed: {:?}",
                    mapped_res.err()
                );
            }
        }
    }
    if let Some(res) = try_http_exception(protocol, &err).await? {
        return Ok(res);
    }
    send_internal_error(protocol, method, path, err).await
}
