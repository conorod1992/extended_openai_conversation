# Extended OpenAI frontend tooling

The shipped frontend source lives under
`custom_components/extended_openai_conversation_responses/frontend/`.

This `frontend/` package provides the TypeScript/Vitest/Vite toolchain used to
type-check frontend tests and build the production management bundle.

## Commands

```bash
npm ci
npm run check
npm test
npm run build
```

`npm run build` writes the tracked production bundle under
`custom_components/extended_openai_conversation_responses/frontend/dist/`.
The Vite entry point is the production `management-panel.js` module.

## Open tabs upgrading from 7.0.0

`public/assets/` contains three unchanged re-export modules from the 7.0.0
tag (`ca66abc6`). An open Function or Short-term Memory editor already has
the implementations in the browser's module map. On reconnect the old
recovery code imports these additional URLs for the first time. Vite copies
them into the build so the old document can finish that import.

Keep the published URLs byte-identical. Do not redirect them to new editor
code or add them to the current module graph. Remove these files and their
digest test together when retiring direct open-tab upgrades from 7.0.0.
New recovery paths should reuse the loaded route modules.
