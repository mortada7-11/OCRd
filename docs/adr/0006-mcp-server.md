# 0006: The MCP server is a client of the HTTP API that passes on the agent's key

- Status: Accepted
- Date: 2026-12-23

## Context

Agents need tools to submit documents, follow jobs, read results and delete jobs, under the same keys, scopes, limits and ownership rules as the HTTP API. What they read comes from documents that anyone may have written, and an agent acts on what it reads. The deployment is air-gapped.

## Decision

1. **It is a separate service that calls the HTTP API**, like the web UI. The alternative, tools inside the API process, would need its own copy of authentication, rate limits and error handling, which the API applies to HTTP requests. The cost is an extra process and one to four API requests per tool call.
2. **It holds no key and passes on the caller's.** The API then decides everything, a revoked key stops working at once, and jobs belong to the agent's key. The MCP specification forbids passing on tokens that were issued for another service. These are not: both services are OCRd, and tokens that do not have the form of its keys are refused.
3. **There is no OAuth.** It would need an authorization server, while API keys already exist and every common client can send a header.
4. **It keeps no state.** Each request carries its key, so no session can be taken over or used with another key, and any number of processes can run.
5. **Text that a document or its uploader can influence goes into a frame**: two tags with a random name for each reply, after a sentence that says where the text comes from and that it is not to be obeyed. A fixed tag could be closed by a document that contains it. File names, warnings and error messages can quote a document too, so they get the same frame, and only their codes appear outside. The exceptions are errors whose messages contain only the service's own words. They are on a list, so the message of an error that nobody thought of is framed.
6. **Tools return text only.** With structured output as well, some clients would give the agent the structured part, without the frame.
7. **Files can stay out of the conversation.** A model cannot write out a scan in base64. `create_upload` and `get_download_url` give it presigned URLs, which it can use without knowing its key. Small files can still be sent inside a call, by programs that build the call themselves.
8. **Requests from web pages are refused, and the `Host` header is not checked.** The check protects servers without authentication from pages that rebind their name. Here such a page has no key, and an allowlist would be one more setting that breaks deployments.

9. **It limits the memory that all requests hold together.** The body of a request is in memory before the API sees its key, so anyone who reaches the port could fill it with invented keys. Asking the API first would cost a request for every call. When the limit is reached, large submissions get 503, while small calls still work.
10. **Every submission has an idempotency key.** If the agent gives none, the server makes one and names it when the API's answer is lost. Trying again as the reply says then cannot start a second job.

## Consequences

- A frame makes an injection visible to the agent, but does not make it harmless. Scopes are what limits the damage.
- Someone without a valid key can connect and list the tools, which are public anyway. The first tool call fails. Such clients cannot use up the memory, but they can keep others out: a few large bodies that never end stop submissions with a file inside, and 256 requests that never end stop every call. Each lasts at most 60 seconds. Only a reverse proxy or firewall that limits each client can prevent that; the port is on 127.0.0.1 by default.
- A tool call that fails is an HTTP 200 for the MCP protocol, so its telemetry counts tool calls by outcome besides requests. It does not log the key prefix, because it does not know whether the key is valid.
- The API sees the address of the MCP server, not of the agent. All calls with invalid keys share that address's limit; valid keys are not affected.
- With local storage there are no presigned URLs. An agent then needs its key, and access to the API, to exchange files outside the conversation.
- The descriptions of the tools list the output kinds again. A test compares them with the API's.
