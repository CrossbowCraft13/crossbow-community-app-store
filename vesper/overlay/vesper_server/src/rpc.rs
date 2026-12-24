use axum::http::StatusCode;
use base64::Engine as _;
use serde::de::DeserializeOwned;
use serde::Serialize;
use serde_json::{Map, Value};

pub type Args = Map<String, Value>;

pub struct RpcError {
    pub status: StatusCode,
    pub message: String,
}

impl RpcError {
    pub fn unknown(name: &str) -> Self {
        Self {
            status: StatusCode::NOT_FOUND,
            message: format!("unknown function {name}"),
        }
    }

    pub fn bad(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::BAD_REQUEST,
            message: message.into(),
        }
    }
}

impl From<anyhow::Error> for RpcError {
    fn from(error: anyhow::Error) -> Self {
        Self {
            status: StatusCode::UNPROCESSABLE_ENTITY,
            message: format!("{error:#}"),
        }
    }
}

/// A missing argument reads as null, which is what optional ones expect.
pub fn arg<T: DeserializeOwned>(args: &mut Args, name: &str) -> Result<T, RpcError> {
    serde_json::from_value(args.remove(name).unwrap_or(Value::Null))
        .map_err(|error| RpcError::bad(format!("{name}: {error}")))
}

/// Binary arguments travel as base64.
pub fn bytes(args: &mut Args, name: &str) -> Result<Vec<u8>, RpcError> {
    let text: String = arg(args, name)?;
    base64::engine::general_purpose::STANDARD
        .decode(text)
        .map_err(|error| RpcError::bad(format!("{name}: {error}")))
}

pub fn to_json(value: impl Serialize) -> Result<Value, RpcError> {
    serde_json::to_value(value).map_err(|error| RpcError::from(anyhow::Error::from(error)))
}

/// The core's synchronous functions touch SQLite, nftables or processes.
pub async fn blocking<T: Send + 'static>(
    work: impl FnOnce() -> T + Send + 'static,
) -> Result<T, RpcError> {
    tokio::task::spawn_blocking(work)
        .await
        .map_err(|error| RpcError::from(anyhow::Error::from(error)))
}
