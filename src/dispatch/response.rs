use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString, PyTuple};

use crate::params::header_get_lax;
use crate::response;
use crate::schema::py_to_json_bytes_or_fallback;
use crate::state::HotSnapshot;

use super::contains_crlf;

fn is_unsafe_cookie_line(s: &str) -> bool {
    s.chars().any(|c| c == '\r' || c == '\n' || c.is_control())
}

/// Return value of a user handler, mapped to an HTTP body and headers.
pub(crate) fn map_handler_return(py: Python<'_>, out: &Py<PyAny>) -> PyResult<HandlerMap> {
    let b = out.bind(py);
    // Hot path: try cheap `PyString` / `PyBytes` downcasts FIRST. They cannot be a stream
    // sentinel (which is a custom object) or an `oxyroute.Response` (a dataclass), so we can
    // safely skip the more expensive `getattr("__oxyroute_stream_done__")` (which raises
    // `AttributeError` on plain str) and `is_oxyroute_response` (3× hasattr) checks.
    if let Ok(s) = b.downcast::<PyString>() {
        return Ok(HandlerMap::Simple {
            status: 200,
            body: SimpleBody::PyString(s.clone().unbind()),
            content_type: "text/plain; charset=utf-8".to_string(),
        });
    }
    if let Ok(buf) = b.downcast::<PyBytes>() {
        return Ok(HandlerMap::Simple {
            status: 200,
            body: SimpleBody::PyBytes(buf.clone().unbind()),
            content_type: "application/octet-stream".to_string(),
        });
    }
    // Hot path: check `PyDict` / `PyList` early (issue #217). Neither can be a stream sentinel
    // or an `oxyroute.Response` dataclass. Checking them before `getattr("__oxyroute_stream_done__")`
    // eliminates the `AttributeError` exception machinery on every JSON response.
    if let Ok(d) = b.downcast::<PyDict>() {
        if let Some(st) = d.get_item("status")? {
            if let Some(bd) = d.get_item("body")? {
                let h = d.get_item("headers")?;
                let c = d.get_item("cookies")?;
                if h.is_some() || c.is_some() {
                    return structured_from_status_body(py, &st, &bd, h, c);
                }
                // Require a plausible HTTP status code (100-599, RFC 9110 §15) before treating this
                // dict as a structured response — a plain JSON payload that happens to also have
                // "status" and "body" keys (e.g. `{"status": 1, "body": "x"}`) must round-trip as
                // data, not be reinterpreted as an HTTP response with status 1 (issue #211).
                if let Ok(code) = st.extract::<u16>() {
                    if (100..=599).contains(&code) {
                        if let Ok(bstr) = bd.str() {
                            return Ok(HandlerMap::Simple {
                                status: code,
                                body: SimpleBody::Owned(bstr.to_string().into_bytes()),
                                content_type: "text/plain; charset=utf-8".to_string(),
                            });
                        }
                    }
                }
            }
        }
        // Not a structured response shape — serialize directly to JSON.
        let bytes = py_to_json_bytes_or_fallback(py, b)?;
        return Ok(HandlerMap::Simple {
            status: 200,
            body: SimpleBody::Owned(bytes),
            content_type: "application/json; charset=utf-8".to_string(),
        });
    }
    if b.downcast::<PyList>().is_ok() {
        let bytes = py_to_json_bytes_or_fallback(py, b)?;
        return Ok(HandlerMap::Simple {
            status: 200,
            body: SimpleBody::Owned(bytes),
            content_type: "application/json; charset=utf-8".to_string(),
        });
    }
    if b.downcast::<PyTuple>().is_ok() {
        let bytes = py_to_json_bytes_or_fallback(py, b)?;
        return Ok(HandlerMap::Simple {
            status: 200,
            body: SimpleBody::Owned(bytes),
            content_type: "application/json; charset=utf-8".to_string(),
        });
    }
    if b.getattr("__oxyroute_stream_done__")
        .and_then(|x| x.extract::<bool>())
        .unwrap_or(false)
    {
        return Ok(HandlerMap::AlreadySent);
    }
    // Before `extract::<String>`: some non-`str` objects may still coerce in edge cases;
    // `Response` must be recognized first.
    if is_oxyroute_response(py, b)? {
        return structured_from_response_attrs(py, b);
    }
    if let Ok(s) = b.extract::<String>() {
        return Ok(HandlerMap::Simple {
            status: 200,
            body: SimpleBody::Owned(s.into_bytes()),
            content_type: "text/plain; charset=utf-8".to_string(),
        });
    }
    if let Ok(s) = b.extract::<&str>() {
        return Ok(HandlerMap::Simple {
            status: 200,
            body: SimpleBody::Owned(s.as_bytes().to_vec()),
            content_type: "text/plain; charset=utf-8".to_string(),
        });
    }
    if let Ok(buf) = b.extract::<Vec<u8>>() {
        return Ok(HandlerMap::Simple {
            status: 200,
            body: SimpleBody::Owned(buf),
            content_type: "application/octet-stream".to_string(),
        });
    }
    let bytes = py_to_json_bytes_or_fallback(py, b)?;
    Ok(HandlerMap::Simple {
        status: 200,
        body: SimpleBody::Owned(bytes),
        content_type: "application/json; charset=utf-8".to_string(),
    })
}

/// Criterion helper (issue #110): run [`map_handler_return`] and return the mapped status.
#[doc(hidden)]
pub(crate) fn microbench_map_handler_return(
    py: Python<'_>,
    out: &Bound<'_, PyAny>,
) -> PyResult<u16> {
    match map_handler_return(py, &out.clone().unbind())? {
        HandlerMap::AlreadySent => Ok(0),
        HandlerMap::WithHeaders { status, .. } | HandlerMap::Simple { status, .. } => Ok(status),
    }
}

fn send_simple_body_sync(
    py: Python<'_>,
    protocol: &Py<PyAny>,
    status: u16,
    body: &SimpleBody,
    content_type: &str,
) -> PyResult<()> {
    match body {
        SimpleBody::Owned(bytes) => {
            if bytes.is_empty() {
                response::send_empty_sync(py, protocol, status, Some(content_type))
            } else {
                response::send_bytes_sync(py, protocol, status, bytes, content_type)
            }
        }
        SimpleBody::PyString(s) => {
            let text = s.bind(py).to_str()?;
            response::send_text_sync(py, protocol, status, text, content_type)
        }
        SimpleBody::PyBytes(b) => {
            response::send_pybytes_sync(py, protocol, status, b.bind(py), content_type)
        }
    }
}

pub(crate) enum SimpleBody {
    Owned(Vec<u8>),
    PyString(Py<PyString>),
    PyBytes(Py<PyBytes>),
}

impl SimpleBody {
    fn byte_len(&self, py: Python<'_>) -> PyResult<usize> {
        match self {
            SimpleBody::Owned(v) => Ok(v.len()),
            SimpleBody::PyString(s) => Ok(s.bind(py).to_str()?.len()),
            SimpleBody::PyBytes(b) => Ok(b.bind(py).as_bytes().len()),
        }
    }
}

pub(crate) enum HandlerMap {
    AlreadySent,
    WithHeaders {
        status: u16,
        body: SimpleBody,
        headers: Vec<(String, String)>,
    },
    Simple {
        status: u16,
        body: SimpleBody,
        content_type: String,
    },
}

/// Sync version of [`send_handler_map`]: caller already holds the GIL. Used by the
/// non-streaming hot path to avoid re-acquiring the GIL just to call `protocol.response_*`.
pub(crate) fn send_handler_map_inline(
    py: Python<'_>,
    protocol: &Py<PyAny>,
    is_head: bool,
    mapped: HandlerMap,
) -> PyResult<()> {
    if matches!(mapped, HandlerMap::AlreadySent) {
        return Ok(());
    }
    if is_head {
        match mapped {
            HandlerMap::AlreadySent => Ok(()),
            HandlerMap::WithHeaders {
                status,
                body,
                headers,
            } => response::send_head_len_with_headers_sync(
                py,
                protocol,
                status,
                body.byte_len(py)?,
                headers,
            ),
            HandlerMap::Simple {
                status,
                body,
                content_type,
            } => response::send_head_simple_sync(
                py,
                protocol,
                status,
                body.byte_len(py)?,
                &content_type,
            ),
        }
    } else {
        match mapped {
            HandlerMap::AlreadySent => Ok(()),
            HandlerMap::WithHeaders {
                status,
                body,
                headers,
            } => match body {
                SimpleBody::PyString(s) => {
                    let p = protocol.bind(py);
                    let h = response::build_header_list_from_pairs(py, &headers)?;
                    p.call_method1("response_str", (status, h, s.bind(py)))?;
                    Ok(())
                }
                SimpleBody::PyBytes(b) => {
                    let p = protocol.bind(py);
                    let h = response::build_header_list_from_pairs(py, &headers)?;
                    p.call_method1("response_bytes", (status, h, b.bind(py)))?;
                    Ok(())
                }
                SimpleBody::Owned(v) => {
                    response::send_with_headers_sync(py, protocol, status, &v, headers)
                }
            },
            HandlerMap::Simple {
                status,
                body,
                content_type,
            } => send_simple_body_sync(py, protocol, status, &body, &content_type),
        }
    }
}

/// Merges security headers and CORS headers into outgoing response.
/// Uses native compiled configs without Python calls if available (issue #218),
/// or falls back to calling `response_header_pairs` on the Python config objects.
pub(crate) fn merge_config_response_headers(
    py: Python<'_>,
    snapshot: &HotSnapshot,
    scope: &Bound<'_, PyAny>,
    mapped: HandlerMap,
) -> PyResult<HandlerMap> {
    if matches!(mapped, HandlerMap::AlreadySent) {
        return Ok(mapped);
    }
    // 1. Security headers (if_absent = true)
    let mapped = if let Some(ref sec) = snapshot.compiled_security_headers {
        let scheme = scope
            .getattr("scheme")
            .ok()
            .and_then(|s| s.extract::<String>().ok())
            .unwrap_or_default();
        let pairs = sec.response_header_pairs(&scheme);
        merge_header_pairs_if_absent(mapped, &pairs)?
    } else if let Some(ref sec_py) = snapshot.security_headers {
        let pairs: Vec<(String, String)> = sec_py
            .call_method1(py, "response_header_pairs", (scope,))?
            .extract(py)?;
        merge_header_pairs_if_absent(mapped, &pairs)?
    } else {
        mapped
    };

    // 2. CORS headers (replace = true)
    let mapped = if let Some(ref cors) = snapshot.compiled_cors {
        let headers = scope.getattr("headers")?;
        if let Some(origin) = header_get_lax(&headers, "origin") {
            let pairs = cors.response_header_pairs(&origin);
            merge_header_pairs_replace(mapped, &pairs)?
        } else {
            mapped
        }
    } else if let Some(ref cors_py) = snapshot.cors {
        let headers = scope.getattr("headers")?;
        if header_get_lax(&headers, "origin").is_none() {
            mapped
        } else {
            let pairs: Vec<(String, String)> = cors_py
                .call_method1(py, "response_header_pairs", (scope,))?
                .extract(py)?;
            merge_header_pairs_replace(mapped, &pairs)?
        }
    } else {
        mapped
    };

    Ok(mapped)
}

fn merge_header_pairs_replace(
    mapped: HandlerMap,
    extra: &[(String, String)],
) -> PyResult<HandlerMap> {
    if extra.is_empty() {
        return Ok(mapped);
    }
    match mapped {
        HandlerMap::AlreadySent => Ok(HandlerMap::AlreadySent),
        HandlerMap::WithHeaders {
            status,
            body,
            mut headers,
        } => {
            for (a, b) in extra {
                headers.retain(|(k, _)| !k.eq_ignore_ascii_case(a));
                headers.push((a.clone(), b.clone()));
            }
            Ok(HandlerMap::WithHeaders {
                status,
                body,
                headers,
            })
        }
        HandlerMap::Simple {
            status,
            body,
            content_type,
        } => {
            let mut headers = vec![("content-type".to_string(), content_type)];
            for (a, b) in extra {
                headers.retain(|(k, _)| !k.eq_ignore_ascii_case(a));
                headers.push((a.clone(), b.clone()));
            }
            Ok(HandlerMap::WithHeaders {
                status,
                body,
                headers,
            })
        }
    }
}

fn merge_header_pairs_if_absent(
    mapped: HandlerMap,
    extra: &[(String, String)],
) -> PyResult<HandlerMap> {
    if extra.is_empty() {
        return Ok(mapped);
    }
    match mapped {
        HandlerMap::AlreadySent => Ok(HandlerMap::AlreadySent),
        HandlerMap::WithHeaders {
            status,
            body,
            mut headers,
        } => {
            for (a, b) in extra {
                if !headers.iter().any(|(k, _)| k.eq_ignore_ascii_case(a)) {
                    headers.push((a.clone(), b.clone()));
                }
            }
            Ok(HandlerMap::WithHeaders {
                status,
                body,
                headers,
            })
        }
        HandlerMap::Simple {
            status,
            body,
            content_type,
        } => {
            let mut headers = vec![("content-type".to_string(), content_type)];
            for (a, b) in extra {
                if !headers.iter().any(|(k, _)| k.eq_ignore_ascii_case(a)) {
                    headers.push((a.clone(), b.clone()));
                }
            }
            Ok(HandlerMap::WithHeaders {
                status,
                body,
                headers,
            })
        }
    }
}

fn is_oxyroute_response(_py: Python<'_>, b: &Bound<'_, PyAny>) -> PyResult<bool> {
    // `oxyroute.Response` (dataclass): not a plain dict; has instance attributes
    // `status` / `body` / `headers` (and optional `cookies`). Avoid `isinstance` /
    // `import oxyroute` from the shared library — ABI / import subtleties can differ.
    if b.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    Ok(b.hasattr("status")? && b.hasattr("body")? && b.hasattr("headers")?)
}

fn structured_from_response_attrs(py: Python<'_>, b: &Bound<'_, PyAny>) -> PyResult<HandlerMap> {
    let st = b.getattr("status")?;
    let body = b.getattr("body")?;
    let headers = b.getattr("headers")?;
    let cookies = b.getattr("cookies")?;
    structured_from_status_body(py, &st, &body, Some(headers), Some(cookies))
}

fn structured_from_status_body(
    py: Python<'_>,
    st: &Bound<'_, PyAny>,
    body_val: &Bound<'_, PyAny>,
    headers: Option<Bound<'_, PyAny>>,
    cookies: Option<Bound<'_, PyAny>>,
) -> PyResult<HandlerMap> {
    let status: u16 = st.extract()?;
    let (body, default_ct) = value_to_bytes_and_ct(py, body_val)?;
    let mut has_ct = false;
    let mut pairs: Vec<(String, String)> = Vec::new();
    if let Some(h) = headers {
        if !h.is_none() {
            let d = h.downcast::<PyDict>()?;
            for (k, v) in d.iter() {
                let key: String = k.extract()?;
                let val: String = v.extract()?;
                if contains_crlf(&key) || contains_crlf(&val) {
                    return Err(pyo3::exceptions::PyValueError::new_err(
                        "unsafe response header contains CR or LF",
                    ));
                }
                if key.eq_ignore_ascii_case("content-type") {
                    has_ct = true;
                }
                pairs.push((key, val));
            }
        }
    }
    if !has_ct {
        pairs.insert(0, ("content-type".to_string(), default_ct));
    }
    if let Some(c) = cookies {
        if !c.is_none() {
            for item in c.downcast::<PyList>()?.iter() {
                let s: String = item.extract()?;
                if is_unsafe_cookie_line(&s) {
                    return Err(pyo3::exceptions::PyValueError::new_err(
                        "unsafe set-cookie value contains control characters",
                    ));
                }
                pairs.push(("set-cookie".to_string(), s));
            }
        }
    }
    Ok(HandlerMap::WithHeaders {
        status,
        body: SimpleBody::Owned(body),
        headers: pairs,
    })
}

/// JSON body, etc.
fn value_to_bytes_and_ct(py: Python<'_>, b: &Bound<'_, PyAny>) -> PyResult<(Vec<u8>, String)> {
    if b.is_none() {
        return Ok((Vec::new(), "text/plain; charset=utf-8".to_string()));
    }
    if let Ok(s) = b.downcast::<PyString>() {
        return Ok((
            s.to_string().into_bytes(),
            "text/plain; charset=utf-8".to_string(),
        ));
    }
    if let Ok(buf) = b.downcast::<PyBytes>() {
        return Ok((
            buf.as_bytes().to_vec(),
            "application/octet-stream".to_string(),
        ));
    }
    if b.is_instance_of::<PyDict>() || b.is_instance_of::<PyList>() || b.is_instance_of::<PyTuple>()
    {
        let bytes = py_to_json_bytes_or_fallback(py, b)?;
        return Ok((bytes, "application/json; charset=utf-8".to_string()));
    }
    if let Ok(s) = b.extract::<String>() {
        return Ok((s.into_bytes(), "text/plain; charset=utf-8".to_string()));
    }
    if let Ok(s) = b.extract::<&str>() {
        return Ok((
            s.as_bytes().to_vec(),
            "text/plain; charset=utf-8".to_string(),
        ));
    }
    if let Ok(buf) = b.extract::<Vec<u8>>() {
        return Ok((buf, "application/octet-stream".to_string()));
    }
    let bytes = py_to_json_bytes_or_fallback(py, b)?;
    Ok((bytes, "application/json; charset=utf-8".to_string()))
}
