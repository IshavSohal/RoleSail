# RoleSail Chrome extension

This directory is a directly loadable Manifest V3 extension; it has no build step.

1. Start RoleSail with `rolesail dashboard`.
2. In Chrome, open `chrome://extensions`, enable **Developer mode**, choose **Load unpacked**, and select this directory.
3. In the RoleSail dashboard, open **Profile and preferences**, generate a browser-extension pairing code, then enter it in the extension side panel.
4. Open an application form, click the RoleSail toolbar icon, and choose **Fill this page**.

The extension fills only the current top-level page. It deliberately does not press Next or Submit, solve CAPTCHAs, enter passwords, or reach into cross-origin iframes. Generated prose is outlined in amber and must be reviewed.

Deterministic matching works without another provider. To enable Jev as a fallback classifier for ambiguous, non-sensitive fields, add `TYPESAFE_API_KEY` to `~/.rolesail/.env`; `JEV_MODEL` defaults to `jev-latest`. Jev receives field labels and choices, not candidate profile values. Short-answer prose continues to use RoleSail's configured Gemini, OpenAI, or local LLM provider.
