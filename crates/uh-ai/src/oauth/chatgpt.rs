//! Sign in with `ChatGPT`, with permission to use the plan: the flow `OpenAI`
//! documents for open-source apps
//! (<https://developers.openai.com/siwc/token-sharing-open-source>).
//!
//! The first sign-in registers this app for the user: it starts as
//! [`REGISTRATION_CLIENT_ID`] and the browser's redirect brings back the
//! client id issued for that account. The exchange, the refreshes and the
//! later sign-ins of the account use the issued one. The tokens are for
//! `https://api.openai.com/v1` only.

use std::time::Duration;

use base64::Engine as _;
use rsa::pkcs1v15::{Signature, VerifyingKey};
use rsa::signature::Verifier as _;
use serde_json::Value;
use url::Url;

use super::callback::CodexCallbackServer;
use super::pkce::{generate_pkce, random_token};
use super::provider_http::{ProviderHttp, ProviderHttpMethod, ProviderHttpRequest};
use super::types::OAuthLoginUi;

const ISSUER: &str = "https://auth.openai.com";
const AUTHORIZE_URL: &str = "https://auth.openai.com/api/accounts/authorize";
const TOKEN_URL: &str = "https://auth.openai.com/api/accounts/oauth/token";
const JWKS_URL: &str = "https://auth.openai.com/.well-known/jwks.json";
/// The API the tokens are for.
pub const CHATGPT_PLAN_BASE_URL: &str = "https://api.openai.com/v1";
/// Starts a registration; never a client id to keep or exchange a code with.
const REGISTRATION_CLIENT_ID: &str = "dynamic_agent_client";
const APP_NAME: &str = "Unharnessed";
/// The permission to use the plan, among [`SCOPES`].
const PLAN_SCOPE: &str = "chatgpt.tokens.use.direct";
const SCOPES: &str =
    "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct";
const INSTRUCTIONS: &str =
    "Complete login in your browser. If the browser is on another machine, paste the final redirect URL here.";
const LOGIN_TIMEOUT_MS: u64 = 30_000;
/// The other agents on the same auth store wait for a refresh.
const REFRESH_TIMEOUT_MS: u64 = 8_000;
/// A token is refreshed this long before it expires.
const EXPIRY_SKEW_MS: i64 = 5 * 60 * 1000;
/// How far this machine's clock may be ahead of `OpenAI`'s.
const CLOCK_SKEW_SECONDS: i64 = 60;
const CANCEL_POLL_INTERVAL: Duration = Duration::from_millis(250);
/// The error of a login its surface cancelled.
pub const LOGIN_CANCELLED: &str = "Login cancelled";

/// An account this app is registered for: the client id issued for it, and
/// the account's id (the ID token's `sub`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ChatgptAccount {
    pub client_id: String,
    pub subject: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ChatgptTokens {
    pub access: String,
    pub refresh: String,
    /// Wall-clock epoch milliseconds.
    pub expires: i64,
}

/// Sign in with the browser. `host_id` identifies this machine's install
/// (`ext_agent_host_id`); `known` is the account already signed in, which a
/// new sign-in must be for.
///
/// # Errors
///
/// Returns an error when the login is cancelled ([`LOGIN_CANCELLED`]) or
/// refused, when a redirect, a token or an account is not the expected one,
/// or when a request fails.
pub async fn login_chatgpt(
    http: &dyn ProviderHttp,
    ui: &dyn OAuthLoginUi,
    host_id: &str,
    known: Option<&ChatgptAccount>,
) -> Result<(ChatgptAccount, ChatgptTokens), String> {
    if ui.is_cancelled() {
        return Err(LOGIN_CANCELLED.to_string());
    }
    let (verifier, challenge) = generate_pkce();
    let state = random_token();
    let nonce = random_token();
    let server = CodexCallbackServer::start(&state).await;
    let redirect_uri = server.redirect_uri();
    let url = authorization_url(&redirect_uri, &challenge, &state, &nonce, host_id, known);
    ui.on_auth(&url, Some(INSTRUCTIONS));

    let query = wait_for_redirect(&server, ui).await?;
    let Redirect {
        code,
        client_id,
        scope,
    } = read_redirect(&query, &state, known)?;
    if ui.is_cancelled() {
        return Err(LOGIN_CANCELLED.to_string());
    }
    ui.on_progress("Exchanging authorization code for tokens...");
    let answer = token_request(
        http,
        &[
            ("grant_type", "authorization_code"),
            ("client_id", &client_id),
            ("code", &code),
            ("code_verifier", &verifier),
            ("redirect_uri", &redirect_uri),
            ("resource", CHATGPT_PLAN_BASE_URL),
        ],
        "exchange",
        LOGIN_TIMEOUT_MS,
    )
    .await?;
    let keys = signing_keys(http).await?;
    let subject = verified_subject(
        text(&answer, "id_token")?,
        &keys,
        &client_id,
        &nonce,
        now_ms() / 1000,
    )?;
    if known.is_some_and(|known| known.subject != subject) {
        return Err(
            "this is another ChatGPT account than the one signed in. Log out first to change account."
                .to_string(),
        );
    }
    // The token answer decides; the redirect speaks when it is silent. With
    // neither, the grant is the one asked for (RFC 6749, 5.1).
    let granted = answer["scope"].as_str().or(scope.as_deref());
    if granted.is_some_and(|granted| !granted.split_whitespace().any(|scope| scope == PLAN_SCOPE)) {
        return Err(PLAN_REFUSED.to_string());
    }
    let tokens = tokens_from(&answer, None)?;
    Ok((ChatgptAccount { client_id, subject }, tokens))
}

const PLAN_REFUSED: &str =
    "Unharnessed was not given permission to use your ChatGPT plan. Sign in again and allow it.";

/// Refresh the tokens of the account `client_id` was issued for.
///
/// # Errors
///
/// Returns an error when the request fails or is refused.
pub async fn refresh_chatgpt_tokens(
    http: &dyn ProviderHttp,
    client_id: &str,
    refresh_token: &str,
) -> Result<ChatgptTokens, String> {
    let answer = token_request(
        http,
        &[
            ("grant_type", "refresh_token"),
            ("client_id", client_id),
            ("refresh_token", refresh_token),
            ("resource", CHATGPT_PLAN_BASE_URL),
        ],
        "refresh",
        REFRESH_TIMEOUT_MS,
    )
    .await?;
    tokens_from(&answer, Some(refresh_token))
}

fn authorization_url(
    redirect_uri: &str,
    challenge: &str,
    state: &str,
    nonce: &str,
    host_id: &str,
    known: Option<&ChatgptAccount>,
) -> String {
    let mut url = Url::parse(AUTHORIZE_URL).expect("the authorize url parses");
    let mut query = url.query_pairs_mut();
    match known {
        Some(known) => query.append_pair("client_id", &known.client_id),
        None => query
            .append_pair("client_id", REGISTRATION_CLIENT_ID)
            .append_pair("agent_name_hint", APP_NAME),
    };
    query
        .append_pair("ext_agent_host_id", host_id)
        .append_pair("response_type", "code")
        .append_pair("redirect_uri", redirect_uri)
        .append_pair("scope", SCOPES)
        .append_pair("resource", CHATGPT_PLAN_BASE_URL)
        .append_pair("state", state)
        .append_pair("nonce", nonce)
        .append_pair("code_challenge_method", "S256")
        .append_pair("code_challenge", challenge);
    drop(query);
    url.to_string()
}

/// The query of the redirect: the browser's own, or the one of a pasted URL.
async fn wait_for_redirect(
    server: &CodexCallbackServer,
    ui: &dyn OAuthLoginUi,
) -> Result<String, String> {
    let browser = async {
        match server.wait_for_redirect().await {
            Some(query) => query,
            None => std::future::pending().await,
        }
    };
    let pasted = async {
        match ui.on_manual_code_input() {
            Some(answer) => answer.await,
            None => std::future::pending().await,
        }
    };
    tokio::pin!(browser, pasted);
    let mut tick = tokio::time::interval(CANCEL_POLL_INTERVAL);
    loop {
        if ui.is_cancelled() {
            return Err(LOGIN_CANCELLED.to_string());
        }
        tokio::select! {
            _ = tick.tick() => {}
            query = &mut browser => return Ok(query),
            answer = &mut pasted => {
                let answer = answer.ok_or_else(|| LOGIN_CANCELLED.to_string())?;
                return Url::parse(answer.trim())
                    .ok()
                    .and_then(|url| url.query().map(str::to_string))
                    .ok_or_else(|| {
                        "paste the whole URL the browser ends on, starting with http://127.0.0.1"
                            .to_string()
                    });
            }
        }
    }
}

struct Redirect {
    code: String,
    /// The account's client id.
    client_id: String,
    /// The permissions given, when the redirect says.
    scope: Option<String>,
}

fn read_redirect(
    query: &str,
    state: &str,
    known: Option<&ChatgptAccount>,
) -> Result<Redirect, String> {
    let get = |name: &str| {
        url::form_urlencoded::parse(query.as_bytes())
            .find(|(key, value)| key == name && !value.is_empty())
            .map(|(_, value)| value.into_owned())
    };
    if get("state").as_deref() != Some(state) {
        return Err("OAuth state mismatch".to_string());
    }
    if get("iss").is_some_and(|issuer| issuer != ISSUER) {
        return Err("the redirect does not come from OpenAI".to_string());
    }
    if let Some(error) = get("error") {
        if error == "access_denied" {
            return Err(PLAN_REFUSED.to_string());
        }
        let detail = get("error_description").map_or(String::new(), |detail| format!(": {detail}"));
        return Err(format!("OpenAI refused the sign-in ({error}{detail})"));
    }
    let code = get("code").ok_or("Missing authorization code")?;
    let issued = get("client_id");
    let client_id = match (known, issued) {
        (Some(known), Some(issued)) if issued != known.client_id => {
            return Err("OpenAI answered for another registration of Unharnessed".to_string());
        }
        (Some(known), _) => known.client_id.clone(),
        (None, Some(issued)) if issued != REGISTRATION_CLIENT_ID => issued,
        (None, _) => return Err("OpenAI did not register Unharnessed for this account".to_string()),
    };
    Ok(Redirect {
        code,
        client_id,
        scope: get("scope"),
    })
}

async fn token_request(
    http: &dyn ProviderHttp,
    form: &[(&str, &str)],
    label: &str,
    timeout_ms: u64,
) -> Result<Value, String> {
    let body = url::form_urlencoded::Serializer::new(String::new())
        .extend_pairs(form)
        .finish();
    let response = http
        .request(
            ProviderHttpRequest {
                method: ProviderHttpMethod::Post,
                url: TOKEN_URL.to_string(),
                headers: vec![(
                    "Content-Type".to_string(),
                    "application/x-www-form-urlencoded".to_string(),
                )],
                body: Some(body),
                follow_redirects: false,
            },
            timeout_ms,
        )
        .await
        .map_err(|error| format!("ChatGPT token {label} error: {error}"))?;
    let answer: Value = serde_json::from_str(&response.body).unwrap_or_default();
    if response.ok() {
        return Ok(answer);
    }
    let error = &answer["error"];
    let reason = [error, &error["code"], &error["message"]]
        .into_iter()
        .find_map(Value::as_str)
        .unwrap_or("no reason given");
    Err(format!(
        "ChatGPT token {label} failed ({}): {reason}",
        response.status
    ))
}

/// A field of a token answer. The error never quotes the answer: it holds
/// the other tokens.
fn text<'a>(answer: &'a Value, field: &str) -> Result<&'a str, String> {
    answer[field]
        .as_str()
        .filter(|value| !value.is_empty())
        .ok_or_else(|| format!("the ChatGPT token answer has no {field}"))
}

/// `spent` is the refresh token the answer replaces, kept if it does not.
fn tokens_from(answer: &Value, spent: Option<&str>) -> Result<ChatgptTokens, String> {
    let access = text(answer, "access_token")?.to_string();
    let refresh = match (text(answer, "refresh_token"), spent) {
        (Ok(refresh), _) | (Err(_), Some(refresh)) => refresh.to_string(),
        (Err(error), None) => return Err(error),
    };
    let expires_in = answer["expires_in"]
        .as_i64()
        .ok_or("the ChatGPT token answer has no expires_in")?;
    Ok(ChatgptTokens {
        access,
        refresh,
        expires: now_ms()
            .saturating_add(expires_in.saturating_mul(1000))
            .saturating_sub(EXPIRY_SKEW_MS),
    })
}

async fn signing_keys(http: &dyn ProviderHttp) -> Result<Value, String> {
    let response = http
        .request(
            ProviderHttpRequest {
                method: ProviderHttpMethod::Get,
                url: JWKS_URL.to_string(),
                headers: Vec::new(),
                body: None,
                follow_redirects: false,
            },
            LOGIN_TIMEOUT_MS,
        )
        .await
        .map_err(|error| format!("could not read OpenAI's signing keys: {error}"))?;
    if !response.ok() {
        return Err(format!(
            "could not read OpenAI's signing keys (HTTP {})",
            response.status
        ));
    }
    serde_json::from_str(&response.body)
        .map_err(|error| format!("could not read OpenAI's signing keys: {error}"))
}

/// The account of an ID token, once its signature, issuer, audience, expiry
/// and nonce are checked.
fn verified_subject(
    id_token: &str,
    keys: &Value,
    client_id: &str,
    nonce: &str,
    now_seconds: i64,
) -> Result<String, String> {
    let claims = signed_claims(id_token, keys).ok_or("the ID token is not signed by OpenAI")?;
    let audience = &claims["aud"];
    let for_us = audience.as_str() == Some(client_id)
        || audience
            .as_array()
            .is_some_and(|all| all.iter().any(|one| one.as_str() == Some(client_id)));
    if claims["iss"].as_str() != Some(ISSUER) || !for_us || claims["nonce"].as_str() != Some(nonce)
    {
        return Err("the ID token is not for this sign-in".to_string());
    }
    if claims["exp"]
        .as_i64()
        .is_none_or(|expires| expires + CLOCK_SKEW_SECONDS <= now_seconds)
    {
        return Err("the ID token has expired: check this machine's clock".to_string());
    }
    claims["sub"]
        .as_str()
        .filter(|subject| !subject.is_empty())
        .map(str::to_string)
        .ok_or_else(|| "the ID token names no account".to_string())
}

/// The claims of an RS256 token signed by one of `keys`.
fn signed_claims(token: &str, keys: &Value) -> Option<Value> {
    let decode = |part: &str| {
        base64::engine::general_purpose::URL_SAFE_NO_PAD
            .decode(part)
            .ok()
    };
    let (signed, signature) = token.rsplit_once('.')?;
    let (header, claims) = signed.split_once('.')?;
    let header: Value = serde_json::from_slice(&decode(header)?).ok()?;
    if header["alg"].as_str() != Some("RS256") {
        return None;
    }
    let kid = header["kid"].as_str()?;
    let key = keys["keys"]
        .as_array()?
        .iter()
        .find(|key| key["kid"].as_str() == Some(kid) && key["kty"].as_str() == Some("RSA"))?;
    let number = |name: &str| Some(rsa::BigUint::from_bytes_be(&decode(key[name].as_str()?)?));
    let key = rsa::RsaPublicKey::new(number("n")?, number("e")?).ok()?;
    let signature = Signature::try_from(decode(signature)?.as_slice()).ok()?;
    VerifyingKey::<rsa::sha2::Sha256>::new(key)
        .verify(signed.as_bytes(), &signature)
        .ok()?;
    serde_json::from_slice(&decode(claims)?).ok()
}

// Epoch millis fit i64 for ~292 million years.
#[allow(clippy::cast_possible_truncation)]
fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(i64::MAX, |elapsed| elapsed.as_millis() as i64)
}

/// How a sign-in can go wrong, each a case below:
/// - the redirect: another login's `state`, another issuer, a refusal, no
///   code, no client id issued, the registration's id given back, another
///   registration than the account's, a pasted code instead of the URL;
/// - the ID token: a changed claim, no signature, an algorithm that is not
///   RS256, an unknown key, another issuer, app, sign-in or account, too old;
/// - the grant: no permission to use the plan (in the token answer, or in
///   the redirect when the answer does not say), a token missing, a refusal,
///   an error that would show a token;
/// - a refresh: the answer keeps the refresh token, or rotates it.
#[cfg(test)]
mod tests {
    use super::*;
    use std::future::Future;
    use std::pin::Pin;
    use std::sync::{Mutex, OnceLock};

    use rsa::pkcs1v15::SigningKey;
    use rsa::signature::{SignatureEncoding as _, Signer as _};
    use rsa::traits::PublicKeyParts as _;
    use serde_json::json;

    use super::super::provider_http::ProviderHttpResponse;
    use super::super::types::OAuthPrompt;

    const HOST_ID: &str = "urn:uuid:00000000-0000-4000-8000-000000000000";
    const ISSUED: &str = "oaiapp_issued";

    fn encode(bytes: &[u8]) -> String {
        base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(bytes)
    }

    /// The key `OpenAI` would sign with; small, to be made quickly.
    fn private_key() -> &'static rsa::RsaPrivateKey {
        static KEY: OnceLock<rsa::RsaPrivateKey> = OnceLock::new();
        KEY.get_or_init(|| {
            rsa::RsaPrivateKey::new(&mut rand::thread_rng(), 1024).expect("a key is made")
        })
    }

    fn published_keys() -> Value {
        let key = private_key().to_public_key();
        json!({ "keys": [
            { "kid": "other", "kty": "RSA", "n": "AQAB", "e": "AQAB" },
            {
                "kid": "k1",
                "kty": "RSA",
                "n": encode(&key.n().to_bytes_be()),
                "e": encode(&key.e().to_bytes_be()),
            },
        ] })
    }

    fn signed(header: &Value, claims: &Value) -> String {
        let signed = format!(
            "{}.{}",
            encode(header.to_string().as_bytes()),
            encode(claims.to_string().as_bytes())
        );
        let signature = SigningKey::<rsa::sha2::Sha256>::new(private_key().clone())
            .sign(signed.as_bytes())
            .to_vec();
        format!("{signed}.{}", encode(&signature))
    }

    type ChangeClaims = fn(&mut Value, &mut Value);
    type Forge = fn(String) -> String;
    type ChangeAnswer = fn(&mut Value);

    /// What `OpenAI` and the user do in one sign-in; the default is the good one.
    struct Case {
        known: Option<ChatgptAccount>,
        /// Changes the parameters of the redirect.
        redirect: fn(&mut Vec<(String, String)>),
        /// Changes the header and the claims before they are signed.
        id_token: ChangeClaims,
        /// Changes the signed ID token.
        forge: Forge,
        /// Changes the token answer.
        answer: ChangeAnswer,
        status: u16,
        paste: Option<&'static str>,
    }

    impl Default for Case {
        fn default() -> Self {
            Case {
                known: None,
                redirect: |_| {},
                id_token: |_, _| {},
                forge: |token| token,
                answer: |_| {},
                status: 200,
                paste: None,
            }
        }
    }

    struct Scene {
        case: Case,
        url: Mutex<Option<Url>>,
        requests: Mutex<Vec<ProviderHttpRequest>>,
    }

    impl Scene {
        fn asked(&self, name: &str) -> Option<String> {
            let url = self.url.lock().unwrap();
            let url = url.as_ref().expect("the sign-in URL was shown");
            url.query_pairs()
                .find(|(key, _)| key == name)
                .map(|(_, value)| value.into_owned())
        }

        /// The fields of the one token request.
        fn exchanged(&self) -> Vec<(String, String)> {
            let requests = self.requests.lock().unwrap();
            let sent: Vec<_> = requests.iter().filter(|r| r.url == TOKEN_URL).collect();
            assert_eq!(sent.len(), 1);
            let body = sent[0].body.as_deref().unwrap_or_default();
            url::form_urlencoded::parse(body.as_bytes())
                .into_owned()
                .collect()
        }
    }

    impl OAuthLoginUi for Scene {
        fn on_auth(&self, url: &str, _instructions: Option<&str>) {
            *self.url.lock().unwrap() = Some(Url::parse(url).expect("a URL"));
        }

        fn on_prompt(
            &self,
            _prompt: &OAuthPrompt,
        ) -> Pin<Box<dyn Future<Output = Option<String>> + Send + '_>> {
            Box::pin(async { None })
        }

        fn on_progress(&self, _message: &str) {}

        fn on_manual_code_input(
            &self,
        ) -> Option<Pin<Box<dyn Future<Output = Option<String>> + Send + '_>>> {
            if let Some(paste) = self.case.paste {
                return Some(Box::pin(async move { Some(paste.to_string()) }));
            }
            let mut redirect = vec![
                ("code".to_string(), "the-code".to_string()),
                ("state".to_string(), self.asked("state").unwrap()),
                ("iss".to_string(), ISSUER.to_string()),
                ("client_id".to_string(), ISSUED.to_string()),
            ];
            (self.case.redirect)(&mut redirect);
            let mut url = Url::parse(&self.asked("redirect_uri").unwrap()).unwrap();
            url.query_pairs_mut().extend_pairs(redirect);
            Some(Box::pin(async move { Some(url.to_string()) }))
        }
    }

    impl ProviderHttp for Scene {
        fn request(
            &self,
            request: ProviderHttpRequest,
            _timeout_ms: u64,
        ) -> Pin<Box<dyn Future<Output = Result<ProviderHttpResponse, String>> + Send + '_>>
        {
            let (status, body) = if request.url == JWKS_URL {
                (200, published_keys())
            } else {
                assert_eq!(request.url, TOKEN_URL);
                let mut header = json!({ "alg": "RS256", "kid": "k1" });
                let mut claims = json!({
                    "iss": ISSUER, "aud": [ISSUED], "sub": "user-1",
                    "nonce": self.asked("nonce"), "exp": now_ms() / 1000 + 600,
                });
                (self.case.id_token)(&mut header, &mut claims);
                let mut answer = json!({
                    "access_token": "secret-access", "refresh_token": "secret-refresh",
                    "id_token": (self.case.forge)(signed(&header, &claims)),
                    "expires_in": 3600, "scope": SCOPES,
                });
                (self.case.answer)(&mut answer);
                (self.case.status, answer)
            };
            self.requests.lock().unwrap().push(request);
            Box::pin(async move {
                Ok(ProviderHttpResponse {
                    status,
                    body: body.to_string(),
                })
            })
        }
    }

    async fn sign_in(case: Case) -> (Result<(ChatgptAccount, ChatgptTokens), String>, Scene) {
        let known = case.known.clone();
        let scene = Scene {
            case,
            url: Mutex::new(None),
            requests: Mutex::new(Vec::new()),
        };
        let result = login_chatgpt(&scene, &scene, HOST_ID, known.as_ref()).await;
        (result, scene)
    }

    fn account(client_id: &str, subject: &str) -> ChatgptAccount {
        ChatgptAccount {
            client_id: client_id.to_string(),
            subject: subject.to_string(),
        }
    }

    fn set(redirect: &mut Vec<(String, String)>, name: &str, value: &str) {
        redirect.retain(|(key, _)| key != name);
        redirect.push((name.to_string(), value.to_string()));
    }

    #[tokio::test]
    async fn the_first_sign_in_registers_then_exchanges_with_the_issued_id() {
        let (result, scene) = sign_in(Case::default()).await;
        let (signed_in, tokens) = result.unwrap();
        assert_eq!(signed_in, account(ISSUED, "user-1"));
        assert_eq!(tokens.access, "secret-access");
        assert_eq!(tokens.refresh, "secret-refresh");
        assert!(tokens.expires > now_ms() && tokens.expires < now_ms() + 3_600_000);

        assert_eq!(
            scene.asked("client_id").as_deref(),
            Some("dynamic_agent_client")
        );
        assert_eq!(
            scene.asked("agent_name_hint").as_deref(),
            Some("Unharnessed")
        );
        assert_eq!(scene.asked("ext_agent_host_id").as_deref(), Some(HOST_ID));
        let redirect_uri = scene.asked("redirect_uri").unwrap();
        assert!(
            redirect_uri.starts_with("http://127.0.0.1:"),
            "{redirect_uri}"
        );

        let sent = scene.exchanged();
        let sent = |name: &str| {
            sent.iter()
                .find(|(key, _)| key == name)
                .map(|(_, value)| value.as_str())
        };
        assert_eq!(sent("client_id"), Some(ISSUED));
        assert_eq!(sent("redirect_uri"), Some(redirect_uri.as_str()));
        assert_eq!(sent("resource"), Some("https://api.openai.com/v1"));
        let challenge = {
            use sha2::Digest as _;
            encode(sha2::Sha256::digest(sent("code_verifier").unwrap().as_bytes()).as_slice())
        };
        assert_eq!(
            scene.asked("code_challenge").as_deref(),
            Some(challenge.as_str())
        );
    }

    #[tokio::test]
    async fn signing_in_again_reuses_the_issued_id_even_when_the_redirect_omits_it() {
        let (result, scene) = sign_in(Case {
            known: Some(account(ISSUED, "user-1")),
            redirect: |redirect| redirect.retain(|(key, _)| key != "client_id"),
            ..Case::default()
        })
        .await;
        assert_eq!(result.unwrap().0, account(ISSUED, "user-1"));
        assert_eq!(scene.asked("client_id").as_deref(), Some(ISSUED));
        assert_eq!(scene.asked("agent_name_hint"), None);
    }

    #[tokio::test]
    async fn a_bad_redirect_stops_before_the_exchange() {
        let known = || Some(account(ISSUED, "user-1"));
        let cases: Vec<(&str, Case)> = vec![
            (
                "state mismatch",
                Case {
                    redirect: |redirect| set(redirect, "state", "another-login"),
                    ..Case::default()
                },
            ),
            (
                "does not come from OpenAI",
                Case {
                    redirect: |redirect| set(redirect, "iss", "https://evil.example"),
                    ..Case::default()
                },
            ),
            (
                "not given permission",
                Case {
                    redirect: |redirect| set(redirect, "error", "access_denied"),
                    ..Case::default()
                },
            ),
            (
                "server_error: try later",
                Case {
                    redirect: |redirect| {
                        set(redirect, "error", "server_error");
                        set(redirect, "error_description", "try later");
                    },
                    ..Case::default()
                },
            ),
            (
                "Missing authorization code",
                Case {
                    redirect: |redirect| set(redirect, "code", ""),
                    ..Case::default()
                },
            ),
            (
                "did not register",
                Case {
                    redirect: |redirect| redirect.retain(|(key, _)| key != "client_id"),
                    ..Case::default()
                },
            ),
            (
                "did not register",
                Case {
                    redirect: |redirect| set(redirect, "client_id", REGISTRATION_CLIENT_ID),
                    ..Case::default()
                },
            ),
            (
                "another registration",
                Case {
                    known: known(),
                    redirect: |redirect| set(redirect, "client_id", "oaiapp_other"),
                    ..Case::default()
                },
            ),
            (
                "paste the whole URL",
                Case {
                    paste: Some("the-code"),
                    ..Case::default()
                },
            ),
        ];
        for (expected, case) in cases {
            let (result, scene) = sign_in(case).await;
            let error = result.unwrap_err();
            assert!(error.contains(expected), "{expected}: {error}");
            assert!(scene.requests.lock().unwrap().is_empty(), "{expected}");
        }
    }

    #[tokio::test]
    async fn an_id_token_that_is_not_for_this_sign_in_is_refused() {
        let not_signed = "not signed by OpenAI";
        let not_ours = "not for this sign-in";
        let forged: Vec<(&str, Forge)> = vec![
            (not_signed, |token| {
                // Another account in the claims, under the same signature.
                let parts: Vec<&str> = token.split('.').collect();
                let claims = encode(br#"{"sub":"victim"}"#);
                format!("{}.{claims}.{}", parts[0], parts[2])
            }),
            (not_signed, |token| {
                format!("{}.", token.rsplit_once('.').unwrap().0)
            }),
            (not_signed, |_| "not-a-token".to_string()),
        ];
        let changed: Vec<(&str, ChangeClaims)> = vec![
            (not_signed, |header, _| header["alg"] = json!("none")),
            (not_signed, |header, _| header["alg"] = json!("HS256")),
            (not_signed, |header, _| header["kid"] = json!("unknown")),
            (not_signed, |header, _| header["kid"] = json!("other")),
            (not_ours, |_, claims| {
                claims["iss"] = json!("https://evil.example");
            }),
            (not_ours, |_, claims| claims["aud"] = json!("oaiapp_other")),
            (not_ours, |_, claims| {
                claims["nonce"] = json!("another-login");
            }),
            (not_ours, |_, claims| {
                claims.as_object_mut().unwrap().remove("nonce");
            }),
            ("expired", |_, claims| {
                claims["exp"] = json!(now_ms() / 1000 - 600);
            }),
            ("names no account", |_, claims| claims["sub"] = json!("")),
        ];
        let forged = forged.into_iter().map(|(expected, forge)| {
            let case = Case {
                forge,
                ..Case::default()
            };
            (expected, case)
        });
        let changed = changed.into_iter().map(|(expected, id_token)| {
            let case = Case {
                id_token,
                ..Case::default()
            };
            (expected, case)
        });
        for (index, (expected, case)) in forged.chain(changed).enumerate() {
            let error = sign_in(case).await.0.unwrap_err();
            assert!(error.contains(expected), "case {index}: {error}");
        }

        let (result, _) = sign_in(Case {
            known: Some(account(ISSUED, "user-2")),
            ..Case::default()
        })
        .await;
        let error = result.unwrap_err();
        assert!(error.contains("Log out first"), "{error}");
    }

    #[tokio::test]
    async fn a_token_answer_without_the_plan_or_a_token_is_refused_and_never_shown() {
        let cases: Vec<(&str, u16, ChangeAnswer)> = vec![
            ("not given permission", 200, |answer| {
                answer["scope"] = json!("openid offline_access");
            }),
            ("no refresh_token", 200, |answer| {
                answer["refresh_token"] = Value::Null;
            }),
            ("no access_token", 200, |answer| {
                answer["access_token"] = json!("");
            }),
            ("no id_token", 200, |answer| {
                answer["id_token"] = Value::Null;
            }),
            ("no expires_in", 200, |answer| {
                answer["expires_in"] = Value::Null;
            }),
            ("(400): invalid_grant", 400, |answer| {
                answer["error"] = json!("invalid_grant");
            }),
            ("(403): not_eligible", 403, |answer| {
                answer["error"] = json!({ "code": "not_eligible" });
            }),
            ("(500): no reason given", 500, |_| {}),
        ];
        for (expected, status, answer) in cases {
            let (result, _) = sign_in(Case {
                answer,
                status,
                ..Case::default()
            })
            .await;
            let error = result.unwrap_err();
            assert!(error.contains(expected), "{expected}: {error}");
            assert!(!error.contains("secret"), "{error}");
        }
    }

    #[tokio::test]
    async fn the_redirect_tells_the_grant_when_the_token_answer_does_not() {
        let silent: ChangeAnswer = |answer| answer["scope"] = Value::Null;
        let (result, _) = sign_in(Case {
            redirect: |redirect| set(redirect, "scope", "openid"),
            answer: silent,
            ..Case::default()
        })
        .await;
        assert!(result.unwrap_err().contains("not given permission"));

        // The token answer decides when both speak.
        let (result, _) = sign_in(Case {
            redirect: |redirect| set(redirect, "scope", "openid"),
            ..Case::default()
        })
        .await;
        assert!(result.is_ok());

        let (result, _) = sign_in(Case {
            answer: silent,
            ..Case::default()
        })
        .await;
        assert!(result.is_ok());
    }

    #[test]
    fn a_refresh_takes_the_new_refresh_token_or_keeps_the_spent_one() {
        let rotated = json!({ "access_token": "a", "refresh_token": "new", "expires_in": 3600 });
        assert_eq!(tokens_from(&rotated, Some("old")).unwrap().refresh, "new");
        let kept = json!({ "access_token": "a", "expires_in": 3600 });
        assert_eq!(tokens_from(&kept, Some("old")).unwrap().refresh, "old");
    }
}
