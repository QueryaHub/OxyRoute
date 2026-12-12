mod error;
mod response;
mod websocket;

use std::collections::HashMap;
use std::sync::Arc;

use parking_lot::RwLock;

use jsonwebtoken::decode;
use jsonwebtoken::errors::ErrorKind;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};
use pyo3::IntoPyObjectExt;
use serde_json::Value as JsonValue;

use crate::buffer_pool::RequestBody;
use crate::form::{self, ParsedFile};
use crate::params::{build_request_context, header_get_lax, parse_query, value_for_path_param};
use crate::response as rsgi;
use crate::schema::json_to_py;
use crate::state::{
    match_route_compiled, methods_matching_path_compiled, route_is_trivial_sync, AppState,
    CompiledRouters, HotSnapshot, RouteEntry,
};
use crate::token::{extract_bearer, extract_cookie_value};

use self::error::{send_python_error, send_python_error_sync};
use self::response::{
    map_handler_return, merge_config_response_headers, send_handler_map_inline, HandlerMap,
    SimpleBody,
};
use self::websocket::run_rsgi_websocket;

pub(crate) use self::response::microbench_map_handler_return;

fn contains_crlf(s: &str) -> bool {
    s.contains('\r') || s.contains('\n')
}

#[allow(clippy::too_many_arguments)]
fn run_trivial_sync_route(
    py: Python<'_>,
    protocol: &Py<PyAny>,
    method: &str,
    path: &str,
    is_head: bool,
    entry: &RouteEntry,
    params: &matchit::Params<'_, '_>,
    scope: &pyo3::Bound<'_, PyAny>,
    snapshot: &HotSnapshot,
) -> PyResult<()> {
    let _ = protocol.setattr(
        py,
        "__oxyroute_path_template__",
        entry.extra.path_template.clone(),
    );
    let handler = entry.handler.bind(py);
    let out = if params.is_empty() {
        match handler.call0() {
            Ok(x) => x.unbind(),
            Err(e) => {
                return send_python_error_sync(
                    py,
                    protocol,
                    method,
                    path,
                    e,
                    Some(scope),
                    Some(snapshot),
                );
            }
        }
    } else {
        let kwargs = PyDict::new(py);
        for (k, v) in params.iter() {
            let vpy = if entry.extra.wildcard_params.contains(k) {
                pyo3::types::PyString::new(py, v).into_any().unbind()
            } else {
                value_for_path_param(py, v)
            };
            if let Err(e) = kwargs.set_item(k, vpy) {
                return send_python_error_sync(
                    py,
                    protocol,
                    method,
                    path,
                    e,
                    Some(scope),
                    Some(snapshot),
                );
            }
        }
        match handler.call((), Some(&kwargs)) {
            Ok(x) => x.unbind(),
            Err(e) => {
                return send_python_error_sync(
                    py,
                    protocol,
                    method,
                    path,
                    e,
                    Some(scope),
                    Some(snapshot),
                );
            }
        }
    };
    let mapped = match map_handler_return(py, &out) {
        Ok(m) => m,
        Err(e) => {
            return send_python_error_sync(
                py,
                protocol,
                method,
                path,
                e,
                Some(scope),
                Some(snapshot),
            );
        }
    };
    let mapped = match merge_config_response_headers(py, snapshot, scope, mapped) {
        Ok(m) => m,
        Err(e) => {
            return send_python_error_sync(
                py,
                protocol,
                method,
                path,
                e,
                Some(scope),
                Some(snapshot),
            );
        }
    };
    if let Err(e) = send_handler_map_inline(py, protocol, is_head, mapped) {
        return send_python_error_sync(py, protocol, method, path, e, Some(scope), Some(snapshot));
    }
    Ok(())
}

fn ensure_compiled_snapshot(state: &Arc<RwLock<AppState>>) -> Arc<CompiledRouters> {
    if let Some(c) = state.read().compiled.as_ref() {
        return Arc::clone(c);
    }
    // Acquire the GIL *before* the write lock: `rebuild_snapshot` needs the GIL to clone
    // `Py<PyAny>` handles, and taking a Rust lock first would let another thread hold the
    // GIL while blocked on this same lock — classic AB-BA deadlock (issue #205).
    Python::with_gil(|_py| {
        let mut st = state.write();
        if st.compiled.is_none() {
            st.compiled = Some(Arc::new(st.snapshot_routers()));
            st.rebuild_snapshot();
        }
        Arc::clone(st.compiled.as_ref().expect("just populated"))
    })
}

/// Synchronous RSGI handling for **openapi**, **404**, **405**, and **trivial matched routes**:
/// no `protocol()` body read and no `future_into_py` outer bridge (saves a Tokio task + asyncio
/// Future on these paths).
///
/// Returns `Ok(None)` if [`run_rsgi`] (async) must be used. Middleware, CORS, and security-header
/// presets always defer to async.
pub fn try_rsgi_sync_short_circuit<'py>(
    py: Python<'py>,
    state: &Arc<RwLock<AppState>>,
    snapshot: &HotSnapshot,
    scope: &Bound<'py, PyAny>,
    protocol: &Bound<'py, PyAny>,
) -> PyResult<Option<PyObject>> {
    let proto_obj = scope.getattr("proto")?;
    let proto = proto_obj.extract::<&str>()?;
    if proto == "websocket" {
        return Ok(None);
    }
    if proto != "http" {
        return Ok(Some(py.None()));
    }
    let method_obj = scope.getattr("method")?;
    let method = method_obj.extract::<&str>()?;
    let path_obj = scope.getattr("path")?;
    let path = path_obj.extract::<&str>()?;
    let is_head = method == "HEAD";
    let protocol_py: Py<PyAny> = protocol.clone().unbind();

    // Native CORS preflight handling (issue #218)
    if method == "OPTIONS" {
        if let Some(ref cors) = snapshot.compiled_cors {
            let headers = scope.getattr("headers")?;
            if let Some(raw_acrm) = header_get_lax(&headers, "access-control-request-method") {
                let origin = header_get_lax(&headers, "origin").unwrap_or_default();
                let raw_ach =
                    header_get_lax(&headers, "access-control-request-headers").unwrap_or_default();
                match cors.handle_preflight(&raw_acrm, &origin, &raw_ach) {
                    Ok(preflight_headers) => {
                        rsgi::send_with_headers_sync(
                            py,
                            &protocol_py,
                            204,
                            b"",
                            preflight_headers,
                        )?;
                        return Ok(Some(py.None()));
                    }
                    Err((status, msg)) => {
                        rsgi::send_text_sync(
                            py,
                            &protocol_py,
                            status,
                            msg,
                            "text/plain; charset=utf-8",
                        )?;
                        return Ok(Some(py.None()));
                    }
                }
            }
        }
    }

    if !snapshot.request_middleware.is_empty() || !snapshot.response_middleware.is_empty() {
        return Ok(None);
    }
    if (method == "GET" || method == "HEAD") && path == "/openapi.json" && snapshot.include_openapi
    {
        let _ = protocol_py.setattr(py, "__oxyroute_path_template__", "/openapi.json");
        let doc: Arc<String> = {
            let state_guard = state.read();
            let mut oa = state_guard.openapi.lock();
            if oa.1.is_none() {
                oa.1 = Some(Arc::new(oa.0.to_string()));
            }
            Arc::clone(oa.1.as_ref().unwrap())
        };
        if is_head {
            rsgi::send_head_simple_sync(
                py,
                &protocol_py,
                200,
                doc.len(),
                "application/json; charset=utf-8",
            )?;
        } else {
            rsgi::send_str_sync(
                py,
                &protocol_py,
                200,
                &doc,
                "application/json; charset=utf-8",
            )?;
        }
        return Ok(Some(py.None()));
    }
    // Build the compiled snapshot if it has not been promoted yet. Safe under GIL: only the
    // current thread is in Rust, the prelim read guard above has been dropped, and parking_lot
    // is non-reentrant — no scenario where this write blocks the same thread.
    let compiled = match snapshot.compiled.clone() {
        Some(c) => c,
        None => ensure_compiled_snapshot(state),
    };
    let route_out = match match_route_compiled(&compiled, method, path) {
        None => {
            return Err(pyo3::exceptions::PyValueError::new_err("method"));
        }
        Some(m) => m,
    };
    match route_out {
        Some((idx, params)) => {
            let has_uncompiled_cfg = (snapshot.cors.is_some() && snapshot.compiled_cors.is_none())
                || (snapshot.security_headers.is_some()
                    && snapshot.compiled_security_headers.is_none());
            if has_uncompiled_cfg {
                return Ok(None);
            }
            let routes = Arc::clone(&snapshot.routes);
            let Some(entry) = routes.get(idx) else {
                return Err(pyo3::exceptions::PyRuntimeError::new_err("route index"));
            };
            if route_is_trivial_sync(entry) {
                run_trivial_sync_route(
                    py,
                    &protocol_py,
                    method,
                    path,
                    is_head,
                    entry,
                    &params,
                    scope,
                    snapshot,
                )?;
                return Ok(Some(py.None()));
            }
            Ok(None)
        }
        None => {
            let m = methods_matching_path_compiled(&compiled, path);
            if m.is_empty() {
                rsgi::send_text_sync(
                    py,
                    &protocol_py,
                    404,
                    "Not Found",
                    "text/plain; charset=utf-8",
                )?;
            } else {
                rsgi::send_405_method_not_allowed_sync(py, &protocol_py, &m)?;
            }
            Ok(Some(py.None()))
        }
    }
}

pub async fn run_rsgi(
    state: Arc<RwLock<AppState>>,
    snapshot: HotSnapshot,
    scope: Py<PyAny>,
    protocol: Py<PyAny>,
) -> PyResult<PyObject> {
    // Single GIL block: read proto and scope fields in one acquire/release.
    // Each `Python::with_gil` costs ~100-300ns; coalescing saves ~1µs/req on the http path.
    type RsgiPrelim = (String, String, String, bool);
    let (proto, prelim): (String, Option<RsgiPrelim>) = Python::with_gil(|py| -> PyResult<_> {
        let s = scope.bind(py);
        let proto: String = s.getattr("proto")?.extract()?;
        if proto == "websocket" {
            return Ok((proto, None::<RsgiPrelim>));
        }
        if proto != "http" {
            return Ok((proto, None::<RsgiPrelim>));
        }
        let method: String = s.getattr("method")?.extract()?;
        let path: String = s.getattr("path")?.extract()?;
        let qs: String = s
            .getattr("query_string")
            .and_then(|x| x.extract())
            .unwrap_or_default();
        let is_head = method == "HEAD";
        Ok((proto, Some((method, path, qs, is_head))))
    })?;
    if proto == "websocket" {
        return run_rsgi_websocket(state, snapshot, scope, protocol).await;
    }
    let Some((method, path, query_string, is_head)) = prelim else {
        return Ok(Python::with_gil(|py| py.None()));
    };
    if (method == "GET" || method == "HEAD") && path == "/openapi.json" && snapshot.include_openapi
    {
        let _ = Python::with_gil(|py| {
            protocol.setattr(py, "__oxyroute_path_template__", "/openapi.json")
        });
        let doc: Arc<String> = {
            let state_guard = state.read();
            let mut oa = state_guard.openapi.lock();
            if oa.1.is_none() {
                oa.1 = Some(Arc::new(oa.0.to_string()));
            }
            Arc::clone(oa.1.as_ref().unwrap())
        };
        if is_head {
            return rsgi::send_head_simple(
                &protocol,
                200,
                doc.len(),
                "application/json; charset=utf-8",
            )
            .await;
        }
        return rsgi::send_str(&protocol, 200, &doc, "application/json; charset=utf-8").await;
    }
    if method == "OPTIONS" {
        let is_preflight =
            Python::with_gil(|py| -> PyResult<Option<crate::cors::PreflightResult>> {
                if let Some(ref cors) = snapshot.compiled_cors {
                    let s = scope.bind(py);
                    let headers = s.getattr("headers")?;
                    if let Some(raw_acrm) =
                        header_get_lax(&headers, "access-control-request-method")
                    {
                        let origin = header_get_lax(&headers, "origin").unwrap_or_default();
                        let raw_ach = header_get_lax(&headers, "access-control-request-headers")
                            .unwrap_or_default();
                        return Ok(Some(cors.handle_preflight(&raw_acrm, &origin, &raw_ach)));
                    }
                }
                Ok(None)
            })?;
        if let Some(res) = is_preflight {
            match res {
                Ok(preflight_headers) => {
                    return rsgi::send_with_headers(&protocol, 204, b"", preflight_headers).await;
                }
                Err((status, msg)) => {
                    return rsgi::send_text(&protocol, status, msg, "text/plain; charset=utf-8")
                        .await;
                }
            }
        }
    }
    for mw in snapshot.request_middleware.iter() {
        let out: Py<PyAny> = match Python::with_gil(|py| {
            let f = mw.bind(py);
            f.call1((scope.bind(py), protocol.bind(py)))
                .map(|b| b.unbind())
        }) {
            Ok(x) => x,
            Err(e) => {
                return send_python_error(
                    &protocol,
                    &method,
                    &path,
                    e,
                    Some(&scope),
                    Some(&snapshot),
                )
                .await;
            }
        };
        let skip = Python::with_gil(|py| out.bind(py).is_none());
        if !skip {
            return match Python::with_gil(|py| -> PyResult<()> {
                let mut mapped = map_handler_return(py, &out)?;

                if !snapshot.response_middleware.is_empty()
                    && !matches!(mapped, HandlerMap::AlreadySent)
                {
                    let response_module = py.import("oxyroute.response")?;
                    let response_class = response_module.getattr("Response")?;
                    for res_m in snapshot.response_middleware.iter() {
                        let kwargs = pyo3::types::PyDict::new(py);
                        match &mapped {
                            HandlerMap::Simple {
                                status,
                                body,
                                content_type,
                            } => {
                                let hdrs = pyo3::types::PyDict::new(py);
                                hdrs.set_item("content-type", content_type)?;
                                kwargs.set_item("status", status)?;
                                kwargs.set_item("headers", hdrs)?;
                                match body {
                                    SimpleBody::Owned(v) => kwargs.set_item(
                                        "body",
                                        pyo3::types::PyBytes::new(py, v.as_slice()),
                                    )?,
                                    SimpleBody::PyBytes(b) => kwargs.set_item("body", b)?,
                                    SimpleBody::PyString(s) => kwargs.set_item("body", s)?,
                                }
                            }
                            HandlerMap::WithHeaders {
                                status,
                                body,
                                headers,
                            } => {
                                kwargs.set_item("status", status)?;
                                let hdrs = pyo3::types::PyDict::new(py);
                                for (k, v) in headers {
                                    hdrs.set_item(k, v)?;
                                }
                                kwargs.set_item("headers", hdrs)?;
                                match body {
                                    SimpleBody::Owned(v) => kwargs.set_item(
                                        "body",
                                        pyo3::types::PyBytes::new(py, v.as_slice()),
                                    )?,
                                    SimpleBody::PyBytes(b) => kwargs.set_item("body", b)?,
                                    SimpleBody::PyString(s) => kwargs.set_item("body", s)?,
                                }
                            }
                            HandlerMap::AlreadySent => unreachable!(),
                        }
                        let res_obj = response_class.call((), Some(&kwargs))?;
                        let next_out = res_m.bind(py).call1((scope.bind(py).clone(), res_obj))?;
                        let next_out_py = next_out.unbind();
                        mapped = map_handler_return(py, &next_out_py)?;
                        if matches!(mapped, HandlerMap::AlreadySent) {
                            break;
                        }
                    }
                }

                let mapped = if snapshot.security_headers.is_some() || snapshot.cors.is_some() {
                    let scope_bound = scope.bind(py);
                    merge_config_response_headers(py, &snapshot, scope_bound, mapped)?
                } else {
                    mapped
                };
                send_handler_map_inline(py, &protocol, is_head, mapped)
            }) {
                Ok(()) => Ok(Python::with_gil(|py| py.None())),
                Err(e) => {
                    send_python_error(&protocol, &method, &path, e, Some(&scope), Some(&snapshot))
                        .await
                }
            };
        }
    }
    // Auto-enable compiled route snapshot on first request to keep hot-path matching lock-free
    // even when users forget to call `freeze()` explicitly.
    let compiled = match snapshot.compiled.clone() {
        Some(c) => c,
        None => ensure_compiled_snapshot(&state),
    };
    let route_out = match match_route_compiled(&compiled, &method, &path) {
        None => Err(pyo3::exceptions::PyValueError::new_err("method")),
        Some(m) => Ok(m),
    }?;
    let (route_idx, params) = match route_out {
        Some(x) => x,
        None => {
            let m = methods_matching_path_compiled(&compiled, &path);
            if m.is_empty() {
                return rsgi::send_text(&protocol, 404, "Not Found", "text/plain; charset=utf-8")
                    .await;
            }
            return rsgi::send_405_method_not_allowed(&protocol, &m).await;
        }
    };
    let routes_arc: Arc<Vec<RouteEntry>> = Arc::clone(&snapshot.routes);
    // ``Py<PyAny>::clone`` is GIL-bound; do the route-entry destructure inside `with_gil`.
    let (
        handler,
        is_async,
        require_jwt,
        jwt_cookie,
        jwt_decoding_key,
        jwt_validation,
        read_json_body,
        read_form_body,
        dependencies,
        handler_param_names,
        handler_varkw,
        body_model,
        body_param_name,
        rate_limiter,
        wildcard_params,
    ) = Python::with_gil(|_py| -> PyResult<_> {
        let e = routes_arc
            .get(route_idx)
            .ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("route index"))?;
        Ok((
            e.handler.clone(),
            e.is_async,
            e.require_jwt,
            e.extra.jwt_cookie.clone(),
            e.extra.jwt_decoding_key.clone(),
            e.extra.jwt_validation.clone(),
            e.read_json_body,
            e.read_form_body,
            Arc::clone(&e.extra.dependencies),
            Arc::clone(&e.extra.handler_param_names),
            e.handler_varkw,
            e.body_model.clone(),
            e.extra.body_param_name.clone(),
            e.extra.rate_limiter.clone(),
            Arc::clone(&e.extra.wildcard_params),
        ))
    })?;
    if let Some(ref rl) = rate_limiter {
        let key = Python::with_gil(|py| {
            let s = scope.bind(py);
            crate::rate_limit::extract_rate_limit_key(s, &rl.key_strategy)
        });
        if let crate::rate_limit::RateLimitDecision::Denied { limit, reset_secs } = rl.check(&key) {
            return rsgi::send_429_rate_limited(&protocol, limit, reset_secs).await;
        }
    }
    let may_need_raw_body = handler_varkw || handler_param_names.contains("body");
    let should_read_body = read_json_body || read_form_body || may_need_raw_body;
    let _ = Python::with_gil(|py| {
        protocol.setattr(
            py,
            "__oxyroute_path_template__",
            routes_arc[route_idx].extra.path_template.clone(),
        )
    });
    let max = form::max_body_bytes();
    if should_read_body {
        // Reject an oversized declared body *before* awaiting `protocol()` — Granian's
        // `protocol()` reads the whole body into memory in one shot, so checking the limit
        // only after that read still lets an attacker force a multi-GB allocation per request
        // (issue #206). A `Content-Length` over the limit is rejected up front; bodies sent
        // without `Content-Length` (e.g. chunked transfer-encoding) still fall through to the
        // post-read check below.
        let declared_len: Option<u64> = Python::with_gil(|py| {
            let s = scope.bind(py);
            let headers = s.getattr("headers").ok()?;
            header_get_lax(&headers, "content-length")?.parse().ok()
        });
        if let Some(len) = declared_len {
            if len > max {
                return rsgi::send_text(
                    &protocol,
                    413,
                    r#"{"error":"payload too large"}"#,
                    "application/json; charset=utf-8",
                )
                .await;
            }
        }
    }
    let (body_bytes, body_py_obj): (RequestBody, Option<PyObject>) = if should_read_body {
        let read_fut = Python::with_gil(|py| {
            let p = protocol.bind(py);
            let aw: Bound<PyAny> = p.call0()?;
            pyo3_async_runtimes::tokio::into_future(aw)
        })?;
        let body_obj: PyObject = read_fut.await?;
        let (body, body_py_opt) = Python::with_gil(|py| {
            let b = body_obj.bind(py);
            RequestBody::from_py_any(b)
        });
        if (body.len() as u64) > max {
            return rsgi::send_text(
                &protocol,
                413,
                r#"{"error":"payload too large"}"#,
                "application/json; charset=utf-8",
            )
            .await;
        }
        (body, body_py_opt)
    } else {
        (RequestBody::Empty, None)
    };
    let (auth, cookie_raw): (Option<String>, Option<String>) = if require_jwt {
        Python::with_gil(|py| -> PyResult<(Option<String>, Option<String>)> {
            let s = scope.bind(py);
            let headers = s.getattr("headers")?;
            Ok((
                header_get_lax(&headers, "authorization"),
                header_get_lax(&headers, "cookie"),
            ))
        })?
    } else {
        (None, None)
    };
    let mut claims_val: Option<JsonValue> = None;
    if require_jwt {
        let (dk, val) = match (jwt_decoding_key.as_ref(), jwt_validation.as_ref()) {
            (Some(dk), Some(val)) => (dk, val),
            _ => {
                return rsgi::send_text(&protocol, 401, "Unauthorized", "text/plain; charset=utf-8")
                    .await
            }
        };
        let token: String = match extract_bearer(auth.as_deref()).filter(|s| !s.is_empty()) {
            Some(t) => t,
            None => match (jwt_cookie.as_deref(), cookie_raw.as_deref()) {
                (Some(cname), Some(raw)) => match extract_cookie_value(raw, cname) {
                    Some(t) if !t.is_empty() => t,
                    _ => {
                        return rsgi::send_text(
                            &protocol,
                            401,
                            "Unauthorized",
                            "text/plain; charset=utf-8",
                        )
                        .await;
                    }
                },
                _ => {
                    return rsgi::send_text(
                        &protocol,
                        401,
                        "Unauthorized",
                        "text/plain; charset=utf-8",
                    )
                    .await;
                }
            },
        };
        match decode::<JsonValue>(&token, dk.as_ref(), val.as_ref()) {
            Ok(data) => {
                claims_val = Some(data.claims);
            }
            Err(e) => {
                if matches!(e.kind(), ErrorKind::ExpiredSignature) {
                    return rsgi::send_text(&protocol, 401, "Expired", "text/plain; charset=utf-8")
                        .await;
                }
                return rsgi::send_text(
                    &protocol,
                    401,
                    "Unauthorized",
                    "text/plain; charset=utf-8",
                )
                .await;
            }
        }
    }
    let wants_query = handler_varkw || handler_param_names.contains("query");
    let query_map = if wants_query {
        parse_query(&query_string)
    } else {
        HashMap::new()
    };
    let has_json_body = read_json_body
        && !read_form_body
        && (method == "POST" || method == "PUT" || method == "PATCH" || method == "DELETE")
        && !body_bytes.is_empty();
    let (form_map, form_files): (HashMap<String, String>, Vec<ParsedFile>) = if read_form_body
        && (method == "POST" || method == "PUT" || method == "PATCH" || method == "DELETE")
    {
        if body_bytes.is_empty() {
            (HashMap::new(), vec![])
        } else {
            let ct: PyResult<Option<String>> = Python::with_gil(|py| {
                let s = scope.bind(py);
                let headers = s.getattr("headers")?;
                Ok(header_get_lax(&headers, "content-type"))
            });
            let ct = match ct {
                Ok(x) => x,
                Err(e) => {
                    return send_python_error(
                        &protocol,
                        &method,
                        &path,
                        e,
                        Some(&scope),
                        Some(&snapshot),
                    )
                    .await;
                }
            };
            if ct.as_deref().map(str::is_empty) != Some(false) {
                return rsgi::send_text(
                    &protocol,
                    400,
                    r#"{"error":"missing content-type"}"#,
                    "application/json; charset=utf-8",
                )
                .await;
            }
            let cts = ct.unwrap();
            let lower = cts.to_ascii_lowercase();
            if lower.starts_with("application/x-www-form-urlencoded") {
                (form::parse_urlencoded_form(&body_bytes), vec![])
            } else if lower.starts_with("multipart/form-data") {
                let boundary = match multer::parse_boundary(&cts) {
                    Ok(b) => b,
                    Err(_) => {
                        return rsgi::send_text(
                            &protocol,
                            400,
                            r#"{"error":"invalid multipart boundary"}"#,
                            "application/json; charset=utf-8",
                        )
                        .await
                    }
                };
                let multipart_body = body_bytes.as_bytes().to_vec();
                let parsed = match form::parse_multipart(multipart_body, &boundary).await {
                    Ok(p) => p,
                    Err(e) => {
                        let err_body =
                            serde_json::json!({ "error": format!("multipart: {e}") }).to_string();
                        return rsgi::send_text(
                            &protocol,
                            400,
                            &err_body,
                            "application/json; charset=utf-8",
                        )
                        .await;
                    }
                };
                (parsed.form, parsed.files)
            } else {
                return rsgi::send_text(
                    &protocol,
                    415,
                    r#"{"error":"expected application/x-www-form-urlencoded or multipart/form-data"}"#,
                    "application/json; charset=utf-8",
                )
                .await;
            }
        }
    } else {
        (HashMap::new(), vec![])
    };
    let need_req_ctx = dependencies.iter().any(|d| d.wants_request);
    let request_ctx: Option<Py<PyAny>> = if need_req_ctx {
        match Python::with_gil(|py| -> PyResult<Py<PyAny>> {
            let s = scope.bind(py);
            let d = build_request_context(py, s, &method, &path, &query_string)?;
            Ok(d.unbind())
        }) {
            Ok(o) => Some(o),
            Err(e) => {
                return send_python_error(
                    &protocol,
                    &method,
                    &path,
                    e,
                    Some(&scope),
                    Some(&snapshot),
                )
                .await;
            }
        }
    } else {
        None
    };
    let mut dep_out: Vec<PyObject> = Vec::with_capacity(dependencies.len());
    for (i, dep) in dependencies.iter().enumerate() {
        let o = if dep.is_async {
            let r = match Python::with_gil(|py| -> PyResult<PyObject> {
                let kw = PyDict::new(py);
                if dep.wants_request {
                    if let Some(ref rc) = request_ctx {
                        kw.set_item("request", rc.bind(py))?;
                    }
                }
                for (j, prev_dep) in dependencies[..i].iter().enumerate() {
                    let name = &prev_dep.name;
                    if dep.factory_varkw || dep.factory_params.contains(name) {
                        kw.set_item(name.as_str(), dep_out[j].bind(py))?;
                    }
                }
                let f = dep.factory.bind(py);
                if kw.is_empty() {
                    Ok(f.call0()?.unbind())
                } else {
                    Ok(f.call((), Some(&kw))?.unbind())
                }
            }) {
                Ok(x) => x,
                Err(e) => {
                    return send_python_error(
                        &protocol,
                        &method,
                        &path,
                        e,
                        Some(&scope),
                        Some(&snapshot),
                    )
                    .await;
                }
            };
            let fut = match Python::with_gil(|py| {
                let b = r.bind(py).clone();
                pyo3_async_runtimes::tokio::into_future(b)
            }) {
                Ok(f) => f,
                Err(e) => {
                    return send_python_error(
                        &protocol,
                        &method,
                        &path,
                        e,
                        Some(&scope),
                        Some(&snapshot),
                    )
                    .await;
                }
            };
            match fut.await {
                Ok(x) => x,
                Err(e) => {
                    return send_python_error(
                        &protocol,
                        &method,
                        &path,
                        e,
                        Some(&scope),
                        Some(&snapshot),
                    )
                    .await;
                }
            }
        } else {
            match Python::with_gil(|py| -> PyResult<PyObject> {
                let kw = PyDict::new(py);
                if dep.wants_request {
                    if let Some(ref rc) = request_ctx {
                        kw.set_item("request", rc.bind(py))?;
                    }
                }
                for (j, prev_dep) in dependencies[..i].iter().enumerate() {
                    let name = &prev_dep.name;
                    if dep.factory_varkw || dep.factory_params.contains(name) {
                        kw.set_item(name.as_str(), dep_out[j].bind(py))?;
                    }
                }
                let f = dep.factory.bind(py);
                if kw.is_empty() {
                    Ok(f.call0()?.unbind())
                } else {
                    Ok(f.call((), Some(&kw))?.unbind())
                }
            }) {
                Ok(x) => x,
                Err(e) => {
                    return send_python_error(
                        &protocol,
                        &method,
                        &path,
                        e,
                        Some(&scope),
                        Some(&snapshot),
                    )
                    .await;
                }
            }
        };

        let db_query_opt = Python::with_gil(|py| -> PyResult<Option<crate::db::DBQuery>> {
            let b = o.bind(py);
            if b.is_instance_of::<crate::db::DBQuery>() {
                let q: crate::db::DBQuery = b.extract()?;
                Ok(Some(q))
            } else {
                Ok(None)
            }
        })?;

        let resolved = if let Some(query) = db_query_opt {
            let db_pool = snapshot.db_pool.clone();
            match db_pool {
                Some(pool) => match crate::db::execute_query(&pool, &query).await {
                    Ok(py_rows) => py_rows,
                    Err(e) => {
                        return send_python_error(
                            &protocol,
                            &method,
                            &path,
                            e,
                            Some(&scope),
                            Some(&snapshot),
                        )
                        .await;
                    }
                },
                None => {
                    return send_python_error(
                        &protocol,
                        &method,
                        &path,
                        pyo3::exceptions::PyRuntimeError::new_err(
                            "DBQuery used but database pool is not configured (call app.setup_database first)",
                        ),
                        Some(&scope),
                        Some(&snapshot),
                    )
                    .await;
                }
            }
        } else {
            o
        };

        dep_out.push(resolved);
    }
    let should_pass_form =
        read_form_body && (handler_varkw || handler_param_names.contains("form"));
    let should_pass_files =
        read_form_body && (handler_varkw || handler_param_names.contains("files"));
    let should_pass_protocol = handler_varkw || handler_param_names.contains("protocol");
    let should_pass_body = !read_form_body && !body_bytes.is_empty() && !has_json_body;
    let has_dep_kwargs = dependencies.iter().enumerate().any(|(i, dep)| {
        dep_out.get(i).is_some() && (handler_varkw || handler_param_names.contains(&dep.name))
    });
    let should_use_kwargs = !params.is_empty()
        || !query_map.is_empty()
        || has_dep_kwargs
        || claims_val.is_some()
        || has_json_body
        || should_pass_form
        || should_pass_files
        || should_pass_body
        || should_pass_protocol;
    enum RunHandlerResult {
        Ok((PyObject, bool)),
        ValidationError(String),
        JsonParseError(String),
    }

    let (res, run_async) = match Python::with_gil(|py| -> PyResult<RunHandlerResult> {
        if !should_use_kwargs {
            let res = handler.bind(py).call0()?.unbind();
            return Ok(RunHandlerResult::Ok((res, is_async)));
        }
        let kwargs = PyDict::new(py);
        for (k, v) in params.iter() {
            // A `*name` catch-all always stays `str` (it may contain slashes and is often a
            // filename, e.g. under `StaticFiles`); only single-segment `:name` params get the
            // int/float/bool schema-lite coercion (issue #212).
            let vpy = if wildcard_params.contains(k) {
                pyo3::types::PyString::new(py, v).into_any().unbind()
            } else {
                value_for_path_param(py, v)
            };
            kwargs.set_item(k, vpy)?;
        }
        if !query_map.is_empty() {
            let qd = PyDict::new(py);
            for (k, v) in &query_map {
                qd.set_item(k, v.as_str())?;
            }
            kwargs.set_item("query", qd)?;
        }
        for (i, dep) in dependencies.iter().enumerate() {
            if let Some(oo) = dep_out.get(i) {
                if handler_varkw || handler_param_names.contains(&dep.name) {
                    kwargs.set_item(&dep.name, oo.bind(py))?;
                }
            }
        }
        if let Some(ref c) = claims_val {
            let pyv = json_to_py(py, c)?;
            kwargs.set_item("claims", pyv)?;
        }
        if has_json_body {
            if let Some(ref bm) = body_model {
                let bound_bm = bm.bind(py);
                let py_bytes_bound = match body_py_obj {
                    Some(ref obj) => obj.bind(py).clone(),
                    None => pyo3::types::PyBytes::new(py, body_bytes.as_bytes()).into_any(),
                };
                let validated_res = if bound_bm
                    .hasattr(pyo3::intern!(py, "model_validate_json"))
                    .unwrap_or(false)
                {
                    bound_bm
                        .call_method1(pyo3::intern!(py, "model_validate_json"), (&py_bytes_bound,))
                } else {
                    match crate::schema::json_bytes_to_py(py, body_bytes.as_bytes()) {
                        Ok(pyv) => {
                            if bound_bm
                                .hasattr(pyo3::intern!(py, "model_validate"))
                                .unwrap_or(false)
                            {
                                bound_bm.call_method1(pyo3::intern!(py, "model_validate"), (&pyv,))
                            } else {
                                bound_bm.call1((&pyv,))
                            }
                        }
                        Err(e) => {
                            let err_body =
                                serde_json::json!({ "error": format!("json: {e}") }).to_string();
                            return Ok(RunHandlerResult::JsonParseError(err_body));
                        }
                    }
                };
                match validated_res {
                    Ok(validated) => {
                        let target_name = if body_param_name.is_empty() {
                            "json"
                        } else {
                            body_param_name.as_str()
                        };
                        kwargs.set_item(target_name, &validated)?;
                        if target_name != "json" && handler_varkw {
                            kwargs.set_item("json", &validated)?;
                        }
                    }
                    Err(e) => {
                        let err_str: String = if let Ok(exc_obj) =
                            e.clone_ref(py).into_bound_py_any(py)
                        {
                            if let Ok(j_method) = exc_obj.call_method0(pyo3::intern!(py, "json")) {
                                j_method
                                    .extract::<String>()
                                    .unwrap_or_else(|_| "[]".to_string())
                            } else {
                                "[]".to_string()
                            }
                        } else {
                            "[]".to_string()
                        };
                        let err_json = format!(r#"{{"detail":{err_str}}}"#);
                        return Ok(RunHandlerResult::ValidationError(err_json));
                    }
                }
            } else {
                match crate::schema::json_bytes_to_py(py, body_bytes.as_bytes()) {
                    Ok(pyv) => {
                        kwargs.set_item(pyo3::intern!(py, "json"), pyv)?;
                    }
                    Err(e) => {
                        let err_body =
                            serde_json::json!({ "error": format!("json: {e}") }).to_string();
                        return Ok(RunHandlerResult::JsonParseError(err_body));
                    }
                }
            }
        }
        if read_form_body {
            if should_pass_form {
                let fd = PyDict::new(py);
                for (k, v) in &form_map {
                    fd.set_item(k, v.as_str())?;
                }
                kwargs.set_item("form", fd)?;
            }
            if should_pass_files {
                let fl = PyList::empty(py);
                for f in &form_files {
                    let d = PyDict::new(py);
                    d.set_item("name", f.name.as_str())?;
                    match &f.filename {
                        Some(n) => d.set_item("filename", n.as_str())?,
                        None => d.set_item("filename", py.None())?,
                    }
                    d.set_item("content_type", f.content_type.as_str())?;
                    d.set_item("data", PyBytes::new(py, &f.data))?;
                    fl.append(d)?;
                }
                kwargs.set_item("files", fl)?;
            }
        } else if should_pass_body {
            if let Some(ref py_obj) = body_py_obj {
                kwargs.set_item("body", py_obj.bind(py))?;
            } else {
                kwargs.set_item("body", PyBytes::new(py, body_bytes.as_bytes()))?;
            }
        }
        if should_pass_protocol {
            kwargs.set_item("protocol", protocol.bind(py))?;
        }
        let res = handler.bind(py).call((), Some(&kwargs))?.unbind();
        Ok(RunHandlerResult::Ok((res, is_async)))
    }) {
        Ok(RunHandlerResult::Ok((res, is_async))) => (res, is_async),
        Ok(RunHandlerResult::JsonParseError(err_body)) => {
            return rsgi::send_text(&protocol, 400, &err_body, "application/json; charset=utf-8")
                .await;
        }
        Ok(RunHandlerResult::ValidationError(err_json)) => {
            return rsgi::send_text(&protocol, 422, &err_json, "application/json; charset=utf-8")
                .await;
        }
        Err(e) => {
            return send_python_error(&protocol, &method, &path, e, Some(&scope), Some(&snapshot))
                .await;
        }
    };
    let handler_out: PyObject = if run_async {
        let fut = match Python::with_gil(|py| {
            let b = res.bind(py).clone();
            pyo3_async_runtimes::tokio::into_future(b)
        }) {
            Ok(f) => f,
            Err(e) => {
                return send_python_error(
                    &protocol,
                    &method,
                    &path,
                    e,
                    Some(&scope),
                    Some(&snapshot),
                )
                .await;
            }
        };
        match fut.await {
            Ok(x) => x,
            Err(e) => {
                return send_python_error(
                    &protocol,
                    &method,
                    &path,
                    e,
                    Some(&scope),
                    Some(&snapshot),
                )
                .await;
            }
        }
    } else {
        res
    };
    // Inline map + (optional) cfg merge + RSGI send in ONE GIL block. RSGI response_*
    // calls are fire-and-forget on the protocol object; folding the send here saves
    // 1-2 extra GIL acquires on the response path.
    match Python::with_gil(|py| -> PyResult<()> {
        let mut mapped = map_handler_return(py, &handler_out)?;

        if !snapshot.response_middleware.is_empty() && !matches!(mapped, HandlerMap::AlreadySent) {
            let response_module = py.import("oxyroute.response")?;
            let response_class = response_module.getattr("Response")?;
            for res_m in snapshot.response_middleware.iter() {
                let kwargs = pyo3::types::PyDict::new(py);
                match &mapped {
                    HandlerMap::Simple {
                        status,
                        body,
                        content_type,
                    } => {
                        let hdrs = pyo3::types::PyDict::new(py);
                        hdrs.set_item("content-type", content_type)?;
                        kwargs.set_item("status", status)?;
                        kwargs.set_item("headers", hdrs)?;
                        match body {
                            SimpleBody::Owned(v) => kwargs
                                .set_item("body", pyo3::types::PyBytes::new(py, v.as_slice()))?,
                            SimpleBody::PyBytes(b) => kwargs.set_item("body", b)?,
                            SimpleBody::PyString(s) => kwargs.set_item("body", s)?,
                        }
                    }
                    HandlerMap::WithHeaders {
                        status,
                        body,
                        headers,
                    } => {
                        kwargs.set_item("status", status)?;
                        let hdrs = pyo3::types::PyDict::new(py);
                        for (k, v) in headers {
                            hdrs.set_item(k, v)?;
                        }
                        kwargs.set_item("headers", hdrs)?;
                        match body {
                            SimpleBody::Owned(v) => kwargs
                                .set_item("body", pyo3::types::PyBytes::new(py, v.as_slice()))?,
                            SimpleBody::PyBytes(b) => kwargs.set_item("body", b)?,
                            SimpleBody::PyString(s) => kwargs.set_item("body", s)?,
                        }
                    }
                    HandlerMap::AlreadySent => unreachable!(),
                }
                let res_obj = response_class.call((), Some(&kwargs))?;
                let next_out = res_m.bind(py).call1((scope.bind(py).clone(), res_obj))?;
                let next_out_py = next_out.unbind();
                mapped = map_handler_return(py, &next_out_py)?;
                if matches!(mapped, HandlerMap::AlreadySent) {
                    break;
                }
            }
        }

        let mapped = if snapshot.security_headers.is_some() || snapshot.cors.is_some() {
            let scope_bound = scope.bind(py);
            merge_config_response_headers(py, &snapshot, scope_bound, mapped)?
        } else {
            mapped
        };
        send_handler_map_inline(py, &protocol, is_head, mapped)
    }) {
        Ok(()) => Ok(Python::with_gil(|py| py.None())),
        Err(e) => {
            send_python_error(&protocol, &method, &path, e, Some(&scope), Some(&snapshot)).await
        }
    }
}
