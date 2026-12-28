# Changelog

## [0.4.0](https://github.com/discmitter/verdict-agent/compare/v0.3.1...v0.4.0) (2026-12-28)


### Features

* **api:** add GET /readyz readiness probe; /healthz stays liveness ([#87](https://github.com/discmitter/verdict-agent/issues/87)) ([5682f9b](https://github.com/discmitter/verdict-agent/commit/5682f9bf40b02968340d52961ded4dd1746427ba))
* **mcp:** local mode answers from the project's own ADRs on the host's CLI ([#83](https://github.com/discmitter/verdict-agent/issues/83)) ([add9450](https://github.com/discmitter/verdict-agent/commit/add9450dcc851a7efe6971feb16630c144561f23))
* **tools:** name the dependency policy with DEPENDENCY_POLICY_SOURCE ([#86](https://github.com/discmitter/verdict-agent/issues/86)) ([ef7ef7f](https://github.com/discmitter/verdict-agent/commit/ef7ef7f2e96540d12365960cbff2978e93746baa))


### Bug Fixes

* **cli:** add an Antigravity CLI engine for Google AI plans ([#89](https://github.com/discmitter/verdict-agent/issues/89)) ([8604152](https://github.com/discmitter/verdict-agent/commit/860415216dc616a79de3b0661dcc126256411ed8))
* **llm:** Claude requests that the current models accept ([#91](https://github.com/discmitter/verdict-agent/issues/91)) ([697893e](https://github.com/discmitter/verdict-agent/commit/697893e1c9e3e30ffa001858650e091e8e79508c))
* **rag:** scan knowledge-base documents for injection, and stop uploads promoting themselves to rules ([#90](https://github.com/discmitter/verdict-agent/issues/90)) ([c50dfe3](https://github.com/discmitter/verdict-agent/commit/c50dfe35a045647dae064a0ea4d4a0eb5b1edc58))
* **redaction:** redact private keys, Google and GitLab tokens, and URL passwords ([#88](https://github.com/discmitter/verdict-agent/issues/88)) ([9889928](https://github.com/discmitter/verdict-agent/commit/98899285436f0ef17d79fc63108fb465008481cc))


### Documentation

* report measured live eval results instead of promising zero false approvals ([#84](https://github.com/discmitter/verdict-agent/issues/84)) ([bcff256](https://github.com/discmitter/verdict-agent/commit/bcff2566b2da6fe7ac286ec5d7eca583eef4297f))
* **runbook:** a red quality gate in the live evals is fixed by a change, not a re-run ([#85](https://github.com/discmitter/verdict-agent/issues/85)) ([e174328](https://github.com/discmitter/verdict-agent/commit/e174328a114b613c14c5dc5b24dc4f4e51ebf100))

## [0.3.1](https://github.com/discmitter/verdict-agent/compare/v0.3.0...v0.3.1) (2026-12-28)


### Bug Fixes

* **graph:** risk_level rates the situation, not the recommended option ([#76](https://github.com/discmitter/verdict-agent/issues/76)) ([d1d4319](https://github.com/discmitter/verdict-agent/commit/d1d4319f591d785e70654dae3524826f38802ac7))
* **package:** the wheel carries the UI samples, so verdict serve starts from PyPI ([#81](https://github.com/discmitter/verdict-agent/issues/81)) ([203c8de](https://github.com/discmitter/verdict-agent/commit/203c8dea7c5b250c61bb0d03ac2c91f82c19cfff))
* **pricing:** price model calls with genai-prices instead of a hand-kept table ([#82](https://github.com/discmitter/verdict-agent/issues/82)) ([3560c61](https://github.com/discmitter/verdict-agent/commit/3560c6101b2d9f3610a15ca7c9885472bc239c35))

## [0.3.0](https://github.com/discmitter/verdict-agent/compare/v0.2.0...v0.3.0) (2026-12-23)


### Features

* install verdict-agent from PyPI in the plugins, the hook, APM and the docs ([#73](https://github.com/discmitter/verdict-agent/issues/73)) ([333bb65](https://github.com/discmitter/verdict-agent/commit/333bb65d8a9fb6f7af9809752950e05cafed8943))


### Documentation

* say plainly that the offline heuristic is not a decision model ([#74](https://github.com/discmitter/verdict-agent/issues/74)) ([9026908](https://github.com/discmitter/verdict-agent/commit/9026908bce353998fa96f4a6d90b41d33c073686))

## [0.2.0](https://github.com/discmitter/verdict-agent/compare/v0.1.0...v0.2.0) (2026-12-23)


### Features

* a failed CLI engine hands over to the next allowed one (ADR-A30) ([#59](https://github.com/discmitter/verdict-agent/issues/59)) ([8e23070](https://github.com/discmitter/verdict-agent/commit/8e23070f009da089e45895ead14f07cfbe66100a))
* Agent Skill for coding agents (skills/verdict-agent) ([#10](https://github.com/discmitter/verdict-agent/issues/10)) ([cfd1007](https://github.com/discmitter/verdict-agent/commit/cfd10078eddcbcdcb5c13a492c0c4bf4dbcad962))
* **api:** durable Idempotency-Key records in the verdicts database ([#20](https://github.com/discmitter/verdict-agent/issues/20)) ([2945963](https://github.com/discmitter/verdict-agent/commit/29459639cd91c377c75cb4ac9e47a764b50d6cfc))
* **api:** FastAPI service with API-key auth, idempotency and rate limiting ([a76e813](https://github.com/discmitter/verdict-agent/commit/a76e813769efc32eae63d5e6481c4cb654d69708))
* **api:** GET /api/v1/config for client self-checks; impossible allowed_engines is a 422 ([#58](https://github.com/discmitter/verdict-agent/issues/58)) ([5e0bbd4](https://github.com/discmitter/verdict-agent/commit/5e0bbd44d4a0afaadf1aebd44c65bba95b0ed834))
* **api:** GET /api/v1/knowledge/scopes with per-layer document counts ([#23](https://github.com/discmitter/verdict-agent/issues/23)) ([be50a7b](https://github.com/discmitter/verdict-agent/commit/be50a7b2305e4d5701393c4d4006aa77a7d94214))
* APM package for the skill and the MCP server ([#65](https://github.com/discmitter/verdict-agent/issues/65)) ([9fb3225](https://github.com/discmitter/verdict-agent/commit/9fb3225f4d8b936aff012cab911fdedb741f4a8b))
* ask an API model once more after a malformed reply (ADR-A31) ([#62](https://github.com/discmitter/verdict-agent/issues/62)) ([159cb7a](https://github.com/discmitter/verdict-agent/commit/159cb7aad047222038fc3fc5c22c55667b9bd5ac))
* basis (direct | analogy | none) on verdicts - a signal for the caller, never a gate ([#57](https://github.com/discmitter/verdict-agent/issues/57)) ([cda3d05](https://github.com/discmitter/verdict-agent/commit/cda3d05286ba3a970e61205c0217245fe6b7a723))
* chosen_option_index - which option a verdict chose, as a validated 0-based index ([#33](https://github.com/discmitter/verdict-agent/issues/33)) ([116f63a](https://github.com/discmitter/verdict-agent/commit/116f63ac9d3ac3d59151e2724c3c9a34ef3a27b4))
* chosen_option_index is the option to pursue; rejected_option_index on REJECTED ([#55](https://github.com/discmitter/verdict-agent/issues/55)) ([5710276](https://github.com/discmitter/verdict-agent/commit/57102762d705374a2d2b822bccb74c3b16acc8ab))
* Claude Code / Copilot CLI plugins and the `verdict hook` PR gate (ADR-A33) ([#67](https://github.com/discmitter/verdict-agent/issues/67)) ([ad326bf](https://github.com/discmitter/verdict-agent/commit/ad326bf0bad6bb574bf52960260e0592f14ec788))
* cli provider - coding-agent CLIs on a subscription as verdict models ([#26](https://github.com/discmitter/verdict-agent/issues/26)) ([e87ec0b](https://github.com/discmitter/verdict-agent/commit/e87ec0b90acf6c8fe421f3c50e259772e07c59a7))
* **cli:** verdict calibrate - measure retrieval on your knowledge base, suggest EMBEDDING_MIN_SCORE ([#49](https://github.com/discmitter/verdict-agent/issues/49)) ([1fb7321](https://github.com/discmitter/verdict-agent/commit/1fb73211fb903819d5402eb0c2dfdd7a815b9cdd))
* configurable ADR write-back on resolve (ADR_WRITEBACK, ADR_TEMPLATE_PATH) ([#31](https://github.com/discmitter/verdict-agent/issues/31)) ([118a463](https://github.com/discmitter/verdict-agent/commit/118a463c73731fdd22faddfe244ed230b5895627))
* configurable context and retrieval limits, reported truncation, short rules cited whole ([#36](https://github.com/discmitter/verdict-agent/issues/36)) ([9134bc3](https://github.com/discmitter/verdict-agent/commit/9134bc31d99e2b9027fd841fa7e38032e2d8bd2d))
* **core:** settings, PII redaction, injection detection, provider-agnostic LLM layer ([f749466](https://github.com/discmitter/verdict-agent/commit/f7494665fc6fea7ec76398a4922a1e10c6be80cf))
* daily newer-release check and client/server version warnings (ADR-A34) ([#69](https://github.com/discmitter/verdict-agent/issues/69)) ([da08b34](https://github.com/discmitter/verdict-agent/commit/da08b343a4e15b6a51336b7fc8432a0a4167305b))
* exclude_sources keeps the question's own document out of the grounding ([#14](https://github.com/discmitter/verdict-agent/issues/14)) ([4ffbf2d](https://github.com/discmitter/verdict-agent/commit/4ffbf2d34f7115b3e7d806b26966c5fbb45cd0d6))
* excluded_sources on the verdict - which documents exclude_sources kept out ([#53](https://github.com/discmitter/verdict-agent/issues/53)) ([1ecf692](https://github.com/discmitter/verdict-agent/commit/1ecf692c5e67955902f1022df83a8d9901d7627e))
* filter verdict stats and history by agent, scope, mode, provider and time ([#52](https://github.com/discmitter/verdict-agent/issues/52)) ([118c327](https://github.com/discmitter/verdict-agent/commit/118c3279eae9db31c729c3a7dbb0fa95723803e3))
* **graph:** LangGraph verdict workflow with tool calling and confidence gate ([1ea0106](https://github.com/discmitter/verdict-agent/commit/1ea0106bfeed77d6d2ae34e79cb56c1346004f1c))
* incremental knowledge-base ingest with prune ([#22](https://github.com/discmitter/verdict-agent/issues/22)) ([1eef21d](https://github.com/discmitter/verdict-agent/commit/1eef21d3ae3f3d9c63c0a483bd3f4faba07372bb))
* **kb:** document stats in engine contract and knowledge tab ([25e6073](https://github.com/discmitter/verdict-agent/commit/25e60737c94a19ef8a6805a53d9c469d2bd336b5))
* knowledge layers - only rules ground a verdict, context is labelled background ([#15](https://github.com/discmitter/verdict-agent/issues/15)) ([3f9e636](https://github.com/discmitter/verdict-agent/commit/3f9e636875bf68366ff5591cdd6a7b3ca27abb16))
* MAX_CITATIONS_PER_SOURCE - one long document cannot take every citation slot ([#35](https://github.com/discmitter/verdict-agent/issues/35)) ([0ff8b57](https://github.com/discmitter/verdict-agent/commit/0ff8b57469fb8e02bcbbb4a12505b5c578d4cb09))
* MCP server (verdict mcp) ([#9](https://github.com/discmitter/verdict-agent/issues/9)) ([fa6fecf](https://github.com/discmitter/verdict-agent/commit/fa6fecf08a4ca30f651a9d18f8defa93684bbc82))
* offline heuristic may only escalate; per-request allow_fallback ([#13](https://github.com/discmitter/verdict-agent/issues/13)) ([f1d44cf](https://github.com/discmitter/verdict-agent/commit/f1d44cf6745fe7eb6901b72b69cf0ceb9d3bcf9e))
* optional knowledge scopes per team, domain or project ([#8](https://github.com/discmitter/verdict-agent/issues/8)) ([761f6a0](https://github.com/discmitter/verdict-agent/commit/761f6a062b1ed97dfca8af99538a5d6bff51bb29))
* pluggable tracing backends (OTLP, Langfuse) and self-hosted Phoenix/MLflow/Langfuse via Compose profiles (ADR-A22) ([#39](https://github.com/discmitter/verdict-agent/issues/39)) ([0322c41](https://github.com/discmitter/verdict-agent/commit/0322c41b424b8a29c4dc7277a6e1c0b13e386d68))
* **rag:** configurable multilingual embeddings, one Qdrant collection per model ([#12](https://github.com/discmitter/verdict-agent/issues/12)) ([4aa96f3](https://github.com/discmitter/verdict-agent/commit/4aa96f38c49be64faeed5955312e099ed8de28e5))
* **rag:** hybrid retrieval - dense cosine plus sparse BM25 over words and code identifiers ([#50](https://github.com/discmitter/verdict-agent/issues/50)) ([cb34ca1](https://github.com/discmitter/verdict-agent/commit/cb34ca16d19553d51560c315f5b113c09d6db9bb))
* **rag:** Markdown knowledge base on embedded Qdrant with seed ADRs and runbooks ([cb1114a](https://github.com/discmitter/verdict-agent/commit/cb1114ae4e0b2511adf46baa9af4c3870579d196))
* **rag:** multilingual threshold 0.35 after hybrid retrieval (ADR-A26) ([#56](https://github.com/discmitter/verdict-agent/issues/56)) ([8bb005c](https://github.com/discmitter/verdict-agent/commit/8bb005c93187a4ba4d1408fc213d722f0698dad6))
* recursion guard, a CLI engine never asks verdict-agent again (ADR-A32) ([#66](https://github.com/discmitter/verdict-agent/issues/66)) ([8431393](https://github.com/discmitter/verdict-agent/commit/84313935387f89850f06637df6e699fe0c4dd20b))
* response language - optional BCP 47 language on the request ([#34](https://github.com/discmitter/verdict-agent/issues/34)) ([4b9ade3](https://github.com/discmitter/verdict-agent/commit/4b9ade334cb28163f0ee9ab1840751dd55faa97c))
* retry transient provider errors, per LLM call and per live eval case (ADR-A23) ([#45](https://github.com/discmitter/verdict-agent/issues/45)) ([3c6e52c](https://github.com/discmitter/verdict-agent/commit/3c6e52c181e26bff8f373308569f99dfe7cfda36))
* **stats:** filter and break down agreement by basis ([#61](https://github.com/discmitter/verdict-agent/issues/61)) ([063f9cd](https://github.com/discmitter/verdict-agent/commit/063f9cd52b9ef4d6dfd0b416cad858835d3c686b))
* TELEMETRY_ALLOWED hard switch for trace exporters ([#27](https://github.com/discmitter/verdict-agent/issues/27)) ([97e2f74](https://github.com/discmitter/verdict-agent/commit/97e2f74708587518a9d671b098a45d71bfcd0619))
* **ui,cli:** Gradio control plane and verdict CLI for coding-agent loops ([916c885](https://github.com/discmitter/verdict-agent/commit/916c885be290c803bb18c0958e48aa4bb09b8780))
* **ui:** demo redesign - one-click samples, verdict stamp, KB stats ([211dae3](https://github.com/discmitter/verdict-agent/commit/211dae38459d04ab1a2fb591d6b922a8dc62d739))
* **ui:** incident triage as a full sample card ([8990f5f](https://github.com/discmitter/verdict-agent/commit/8990f5fc2f124c566c41f2e546be78ac9e87dbab))
* **ui:** one-click samples, copyable API snippets and a slimmer result panel ([723a846](https://github.com/discmitter/verdict-agent/commit/723a8463b3f7bdf4243ee6c8102393904a07d557))
* **ui:** show engine handovers and spent plans on the verdict card and in the CLI summary ([#60](https://github.com/discmitter/verdict-agent/issues/60)) ([8e57064](https://github.com/discmitter/verdict-agent/commit/8e57064319229ce5ee5d6ede77f2744f0b0032df))
* **ui:** Stats tab - decisions, latency, cost, agreement and recent verdicts ([#40](https://github.com/discmitter/verdict-agent/issues/40)) ([318b41a](https://github.com/discmitter/verdict-agent/commit/318b41a86a71dd30799e43ec01ca8aee5112f0b3))
* **ui:** verdict stamp identity and hero ([538c90e](https://github.com/discmitter/verdict-agent/commit/538c90e0d9e195de99a0409580668dbfc9861a43))
* Unicode file names and scope segments, NFC-normalised ([#28](https://github.com/discmitter/verdict-agent/issues/28)) ([dbb518c](https://github.com/discmitter/verdict-agent/commit/dbb518cba8ea95cdfb8e5e8c8e6992176b9dc993))
* usage.limit_reached - usage, rate and budget limits as data; spent CLI engine hands over ([#54](https://github.com/discmitter/verdict-agent/issues/54)) ([b6ade6c](https://github.com/discmitter/verdict-agent/commit/b6ade6cd87682746461b11a86004d046e6d0b173))
* verdict feedback (agree/override) and agreement stats ([#29](https://github.com/discmitter/verdict-agent/issues/29)) ([f7b6ff2](https://github.com/discmitter/verdict-agent/commit/f7b6ff20e643e49d37d5e9669056b233b46abbbe))


### Bug Fixes

* **api:** bound the in-memory idempotency store ([7fd570f](https://github.com/discmitter/verdict-agent/commit/7fd570f0c50938cf025d0d73840ec487789d989d))
* **api:** fail fast with 503 + Retry-After while the engine is starting ([#19](https://github.com/discmitter/verdict-agent/issues/19)) ([bacc953](https://github.com/discmitter/verdict-agent/commit/bacc953b9d3b69cc46e7e654ca20e534b00dfc90))
* **api:** trust X-Forwarded-For only for configured proxy hops ([c66ab85](https://github.com/discmitter/verdict-agent/commit/c66ab85e8219e6c3dea4da60dcd21a7f8e7ab5ba))
* asyncio_default_fixture_loop_scope = "function" in [tool.pytest.ini_options]. ([6041892](https://github.com/discmitter/verdict-agent/commit/604189244d570c10aac0254c20e7a64cd5801d41))
* **ci:** pin actions to commit SHAs and drop persisted checkout credentials ([9671b22](https://github.com/discmitter/verdict-agent/commit/9671b22aba7c32197fa1a2c3bbf5144ace30491f))
* **ci:** retry preview cleanup and fail if the label stays ([#11](https://github.com/discmitter/verdict-agent/issues/11)) ([72fc5be](https://github.com/discmitter/verdict-agent/commit/72fc5bef8caa120ec28a3677dc850af3b8fa6e3c))
* **cli:** Copilot gets the request on stdin, without --prompt ([#68](https://github.com/discmitter/verdict-agent/issues/68)) ([79f0de2](https://github.com/discmitter/verdict-agent/commit/79f0de22ed429c0678a8e5d1ae3c0521a1ca785a))
* **config:** remove PUBLIC_DEMO, a setting nothing read ([9c2aaf2](https://github.com/discmitter/verdict-agent/commit/9c2aaf24b63a02a858bea2f6853637d8327e39d4))
* configurable client timeout for remote CLI and MCP calls ([#30](https://github.com/discmitter/verdict-agent/issues/30)) ([8106798](https://github.com/discmitter/verdict-agent/commit/8106798bd022c1ecdef60b69420b16fc15c2e3c5))
* **deploy:** literal "\n" broke the create path of azure-setup.sh ([8ae5c29](https://github.com/discmitter/verdict-agent/commit/8ae5c2983b13f19260d439556b08df7230c3b1c9))
* **deploy:** make Azure bootstrap survive real-world first runs; live demo URL ([7d530ad](https://github.com/discmitter/verdict-agent/commit/7d530add389b5004308ccb96f2c42a001385e944))
* **deploy:** register the ID-based GitHub OIDC subject too ([d00020a](https://github.com/discmitter/verdict-agent/commit/d00020ab3cee4b43c1cfc580574afd4754b03b92))
* **docs:** Mermaid lexical error in the architecture diagram ([d38a32a](https://github.com/discmitter/verdict-agent/commit/d38a32a5963a2dd312125e7e39aa4c6db5282c09))
* **docs:** quote the CLI edge label in the architecture diagram ([b41cf3d](https://github.com/discmitter/verdict-agent/commit/b41cf3df11be35cf0c1a79c656ef2ebff8246e0c))
* every action pinned to a full SHA with a version comment (Dependabot keeps them current); ([9671b22](https://github.com/discmitter/verdict-agent/commit/9671b22aba7c32197fa1a2c3bbf5144ace30491f))
* **graph:** cut escalation reason at a word boundary ([8bdbccc](https://github.com/discmitter/verdict-agent/commit/8bdbcccb72f0b2fbc88b14a2b1ebe62270b5504b))
* **graph:** keep exception messages out of verdicts returned to clients ([e71f281](https://github.com/discmitter/verdict-agent/commit/e71f281b5cd883af2dd37ac86880a2163f2ae6db))
* grounding comes from what the question matched, not the shared context ([#48](https://github.com/discmitter/verdict-agent/issues/48)) ([01b2052](https://github.com/discmitter/verdict-agent/commit/01b20529cb721c824eb12ea645c7b212a03f2348))
* injection detector matches phrases, skips code in diffs, knows Polish ([#21](https://github.com/discmitter/verdict-agent/issues/21)) ([ae990e2](https://github.com/discmitter/verdict-agent/commit/ae990e2c29ac5c89437e64e7266be2ff17d3f262))
* **llm:** count tool-loop rounds, not tool calls, when falling back offline ([313ccbf](https://github.com/discmitter/verdict-agent/commit/313ccbf9016f31e0736546f8c36495bd484f2593))
* **llm:** wall-clock deadline per LLM stage, visible offline fallback, current Gemini model ([6419076](https://github.com/discmitter/verdict-agent/commit/64190767883257897fb9adb343b60ec1c8613a6d))
* logging + structlog write to stderr; the redirect is removed; subprocess test pins the contract. ([774fb48](https://github.com/discmitter/verdict-agent/commit/774fb48e598ec85a523a9f724821598cd84952f6))
* **logging:** write engine logs to stderr and drop the CLI stdout redirect ([774fb48](https://github.com/discmitter/verdict-agent/commit/774fb48e598ec85a523a9f724821598cd84952f6))
* max_entries cap (5,000) that drops the oldest finished entries and never an in-flight run. ([7fd570f](https://github.com/discmitter/verdict-agent/commit/7fd570f0c50938cf025d0d73840ec487789d989d))
* **prompts:** escape every prompt delimiter, case- and whitespace-insensitively ([7aaa2e1](https://github.com/discmitter/verdict-agent/commit/7aaa2e1a5f62d3dfab9469aea334df5a336b6236))
* **rag:** calibrate fastembed grounding threshold and gate it in CI ([043a708](https://github.com/discmitter/verdict-agent/commit/043a70814affff993374e43afb5d48abd55b87dc))
* **rag:** one citation per source+heading in knowledge search ([45e61dc](https://github.com/discmitter/verdict-agent/commit/45e61dcee82aba729cea5ba6f815228c0712a90b))
* redaction leaves timestamps and version numbers in diffs alone ([#25](https://github.com/discmitter/verdict-agent/issues/25)) ([a02b8ad](https://github.com/discmitter/verdict-agent/commit/a02b8adfc32aac2326fe6ffe3f82f7f3cb98ecac))
* **test:** pin pytest-asyncio fixture loop scope ([6041892](https://github.com/discmitter/verdict-agent/commit/604189244d570c10aac0254c20e7a64cd5801d41))
* the verdict gets "&lt;node&gt; failed: &lt;ExceptionType&gt;"; the redacted message is logged server-side. ([e71f281](https://github.com/discmitter/verdict-agent/commit/e71f281b5cd883af2dd37ac86880a2163f2ae6db))
* track completed rounds and hand the fallback the rounds that are left. ([313ccbf](https://github.com/discmitter/verdict-agent/commit/313ccbf9016f31e0736546f8c36495bd484f2593))
* **ui:** auto-load escalations and keep tables on write errors ([e3d82f0](https://github.com/discmitter/verdict-agent/commit/e3d82f0ff9e8775e5d32b2a929ed9abc18066813))
* **ui:** keep wide tables inside the viewport on mobile ([c93969a](https://github.com/discmitter/verdict-agent/commit/c93969a2c2d02526106b9bf67cf0cf13fb82065a))
* **ui:** require an admin key for knowledge-base writes from the public UI ([ff45b46](https://github.com/discmitter/verdict-agent/commit/ff45b46396dbe77fd8193cd782a099049b06a22e))
* unknown context_scopes are reported in warnings instead of silently empty ([#51](https://github.com/discmitter/verdict-agent/issues/51)) ([a5dfa23](https://github.com/discmitter/verdict-agent/commit/a5dfa23adbc2fa314d2143e8385644b40d4b5363))


### Performance Improvements

* **graph:** move blocking embedder, vector store and sqlite calls off the event loop ([944c005](https://github.com/discmitter/verdict-agent/commit/944c005e5cdd20031c03c54d0f9413b7eefc5d6f))
* **redaction:** make the email pattern linear (ReDoS on 60k-char inputs) ([65b966b](https://github.com/discmitter/verdict-agent/commit/65b966b75108cc30ffe1664fb13fb5a7db348a3b))


### Documentation

* ADRs in numerical order (A1-A21) ([#38](https://github.com/discmitter/verdict-agent/issues/38)) ([6ed0440](https://github.com/discmitter/verdict-agent/commit/6ed04406f823f5535838470bb1794593373c9edc))
* architecture decisions, handover runbook, free deployment and integration guides ([1fdf15f](https://github.com/discmitter/verdict-agent/commit/1fdf15fe6f7bc2c5848a3b72bc43f2e8f22896c3))
* documentation site (Starlight on GitHub Pages) with generated reference ([#43](https://github.com/discmitter/verdict-agent/issues/43)) ([381c1af](https://github.com/discmitter/verdict-agent/commit/381c1af92647c338cf9b62214f07a2305377c335))
* overview pages describe the signals, retrieval and reliability work since [#48](https://github.com/discmitter/verdict-agent/issues/48) ([#63](https://github.com/discmitter/verdict-agent/issues/63)) ([f6752ec](https://github.com/discmitter/verdict-agent/commit/f6752ece8385363e2059f827734fce6ff2a46f4e))
* README with live demo, integration contract and AI-assisted delivery notes; MIT license ([e88cff4](https://github.com/discmitter/verdict-agent/commit/e88cff4abf4a319bd5d4196e2047ae52bd6aa803))
* **skill:** teach the Agent Skill the result signals; Copilot CLI install paths ([#64](https://github.com/discmitter/verdict-agent/issues/64)) ([bea8dee](https://github.com/discmitter/verdict-agent/commit/bea8deef6a55a392858e1f28f4773e9c4496fea4))
* technical-editing log of the AI-generated code ([35aafae](https://github.com/discmitter/verdict-agent/commit/35aafae4d01b8faad5d126dac5de20a510177d8a))
* use http://127.0.0.1:7860 instead of localhost ([#24](https://github.com/discmitter/verdict-agent/issues/24)) ([f9e360c](https://github.com/discmitter/verdict-agent/commit/f9e360c44f88832e18453602d6803b9e145d292b))
