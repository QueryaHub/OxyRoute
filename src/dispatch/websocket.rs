use std::sync::Arc;

use parking_lot::RwLock;

use pyo3::prelude::*;

use crate::params::header_get_lax;
use crate::state::{match_ws_route_compiled, AppState, HotSnapshot};
use crate::websocket::WebSocket;

use super::ensure_compiled_snapshot;

/// Dispatch a Granian RSGI WebSocket scope: match `path` in `AppState::websocket` and run
/// the handler with a [`WebSocket`] helper. No matching route → ``protocol.close(1000)``;
/// handler error → close (best-effort) and propagate to logs.
pub(crate) async fn run_rsgi_websocket(
    state: Arc<RwLock<AppState>>,
    snapshot: HotSnapshot,
    scope: Py<PyAny>,
    protocol: Py<PyAny>,
) -> PyResult<PyObject> {
    let path: String =
        Python::with_gil(|py| -> PyResult<String> { scope.bind(py).getattr("path")?.extract() })?;
    let compiled = match snapshot.compiled.clone() {
        Some(c) => c,
        None => ensure_compiled_snapshot(&state),
    };
    let route_match = match_ws_route_compiled(&compiled, &path);
    let Some((route_idx, params)) = route_match else {
        // No route → polite close. ``close`` is sync on RSGIWebsocketProtocol.
        let _ = Python::with_gil(|py| -> PyResult<()> {
            let p = protocol.bind(py);
            let _ = p.call_method1("close", (1000i32,));
            Ok(())
        });
        return Ok(Python::with_gil(|py| py.None()));
    };
    let (handler, is_async, allowed_origins) =
        Python::with_gil(|_py| -> PyResult<(Py<PyAny>, bool, Option<Vec<String>>)> {
            let e = snapshot
                .websocket_routes
                .get(route_idx)
                .ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("ws route index"))?;
            Ok((e.handler.clone(), e.is_async, e.allowed_origins.clone()))
        })?;

    if let Some(origins) = allowed_origins {
        let origin_header: Option<String> = Python::with_gil(|py| {
            let s = scope.bind(py);
            let headers = s.getattr("headers").ok()?;
            header_get_lax(&headers, "origin")
        });

        let is_allowed = if origins.iter().any(|o| o == "*") {
            true
        } else if let Some(ref origin) = origin_header {
            origins
                .iter()
                .any(|allowed| allowed.eq_ignore_ascii_case(origin.trim()))
        } else {
            false
        };

        if !is_allowed {
            log::warn!(
                target: "oxyroute",
                "websocket {path} rejected: origin {:?} not permitted by allowed_origins",
                origin_header
            );
            let _ = Python::with_gil(|py| -> PyResult<()> {
                let p = protocol.bind(py);
                let _ = p.call_method1("close", (1008i32,));
                Ok(())
            });
            return Ok(Python::with_gil(|py| py.None()));
        }
    }

    let path_params: Vec<(String, String)> = params
        .iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect();

    // Acquire the GIL *before* the `state.read()` lock (mandatory hierarchy from issue
    // #205): this runs on a background Tokio worker thread without the GIL, and taking
    // the read lock first would let another thread hold the GIL while blocked on
    // `state.write()` — classic AB-BA deadlock (issue #287).
    let ws_id = Python::with_gil(|py| {
        let st = state.read();
        let id = st
            .next_ws_id
            .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        st.active_websockets
            .lock()
            .insert(id, protocol.clone_ref(py));
        id
    });

    struct ActiveWsGuard {
        state: Arc<RwLock<AppState>>,
        id: usize,
    }

    impl Drop for ActiveWsGuard {
        fn drop(&mut self) {
            // Runs without the GIL; safe because Py<T>::drop (pyo3 0.25) defers
            // the decref to the GIL pool instead of acquiring the GIL here — do
            // not call Python methods on the removed protocol in this body, or
            // the GIL-under-state-lock inversion this PR fixes would return.
            self.state.read().active_websockets.lock().remove(&self.id);
        }
    }

    let _ws_guard = ActiveWsGuard {
        state: Arc::clone(&state),
        id: ws_id,
    };

    let call_result = Python::with_gil(|py| -> PyResult<(PyObject, bool)> {
        let ws = WebSocket::new(py, protocol.clone_ref(py), scope.clone_ref(py), path_params)?;
        let py_ws = Py::new(py, ws)?;
        let res = handler.bind(py).call1((py_ws,))?.unbind();
        Ok((res, is_async))
    });
    let (res, run_async) = match call_result {
        Ok(x) => x,
        Err(e) => {
            log::error!(target: "oxyroute", "websocket {path} handler raised before await: {e}");
            let _ = Python::with_gil(|py| -> PyResult<()> {
                let _ = protocol.bind(py).call_method1("close", (1011i32,));
                Ok(())
            });
            return Ok(Python::with_gil(|py| py.None()));
        }
    };
    if run_async {
        let fut = match Python::with_gil(|py| {
            let b = res.bind(py).clone();
            pyo3_async_runtimes::tokio::into_future(b)
        }) {
            Ok(f) => f,
            Err(e) => {
                log::error!(target: "oxyroute", "websocket {path} bridge: {e}");
                let _ = Python::with_gil(|py| -> PyResult<()> {
                    let _ = protocol.bind(py).call_method1("close", (1011i32,));
                    Ok(())
                });
                return Ok(Python::with_gil(|py| py.None()));
            }
        };
        if let Err(e) = fut.await {
            log::error!(target: "oxyroute", "websocket {path} handler error: {e}");
            let _ = Python::with_gil(|py| -> PyResult<()> {
                let _ = protocol.bind(py).call_method1("close", (1011i32,));
                Ok(())
            });
        }
    }
    Ok(Python::with_gil(|py| py.None()))
}
