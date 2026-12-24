use std::path::PathBuf;

use anyhow::{Context, Result};
use axum::body::Body;
use axum::extract::{Request, State};
use axum::http::{header, HeaderName, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::any;
use axum::Router;
use hyper_util::rt::TokioIo;
use tower_http::services::ServeDir;
use tower_http::set_header::SetResponseHeaderLayer;

// CanvasKit is WebAssembly, and Flutter sets styles from script. Everything is
// served from here, so nothing else may be loaded or contacted.
const CONTENT_SECURITY_POLICY: &str = "default-src 'self'; \
    script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; \
    img-src 'self' data: blob:; font-src 'self' data:; worker-src 'self' blob:; \
    object-src 'none'; base-uri 'self'; frame-ancestors 'self'";

pub async fn run() -> Result<()> {
    let root = PathBuf::from(crate::setting("VESPER_WEB_ROOT", "/usr/share/vesper/web"));
    let address = crate::setting("VESPER_WEB_LISTEN", "0.0.0.0:8080");
    let header = |name: HeaderName, value: &'static str| {
        SetResponseHeaderLayer::overriding(name, HeaderValue::from_static(value))
    };
    let app = Router::new()
        .route("/api/{*path}", any(forward))
        .with_state(crate::engine::socket_path())
        .fallback_service(ServeDir::new(root).precompressed_gzip())
        .layer(header(
            header::CONTENT_SECURITY_POLICY,
            CONTENT_SECURITY_POLICY,
        ))
        // Flutter's file names are not hashed: always revalidate.
        .layer(header(header::CACHE_CONTROL, "no-cache"))
        .layer(header(header::X_CONTENT_TYPE_OPTIONS, "nosniff"))
        .layer(header(header::REFERRER_POLICY, "no-referrer"));
    let listener = tokio::net::TcpListener::bind(&address)
        .await
        .with_context(|| format!("listening on {address}"))?;
    println!("[vesper] web UI on {address}");
    axum::serve(listener, app)
        .with_graceful_shutdown(crate::stopped())
        .await?;
    Ok(())
}

async fn forward(State(socket): State<PathBuf>, request: Request) -> Response {
    match send(&socket, request).await {
        Ok(response) => response,
        Err(error) => {
            eprintln!("[vesper] engine unavailable: {error:#}");
            (
                StatusCode::BAD_GATEWAY,
                axum::Json(serde_json::json!({
                    "error": "The Vesper engine is not running yet. Try again in a moment."
                })),
            )
                .into_response()
        }
    }
}

async fn send(socket: &PathBuf, request: Request) -> Result<Response> {
    let stream = tokio::net::UnixStream::connect(socket).await?;
    let (mut sender, connection) =
        hyper::client::conn::http1::handshake(TokioIo::new(stream)).await?;
    tokio::spawn(connection);
    Ok(sender.send_request(request).await?.map(Body::new))
}
