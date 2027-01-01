# Tracing

Status: **experimental**. Off by default.

With tracing on, every card becomes one trace, sent as OTLP over HTTP to Grafana Tempo or any other OTLP backend. The spans carry
Avalon's own attributes (`avalon.*`) and those of the [OpenTelemetry GenAI conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/)
(`gen_ai.*`), so tools that know the conventions can read them.

**Prompt and reply text are never recorded.** Only sizes are: token counts.

## Turn it on

1. Install the OpenTelemetry packages: `host/observability/install-otel.sh`. It makes a Python environment in your home folder and needs no root.
   Without that script, make one yourself with `opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http`, and put its path into `venv`.
2. Set `enabled` to `true` in `orchestration/observability.json`. Cards that start from then on are traced.

| Field | Type | Default | What it does |
|---|---|---|---|
| `enabled` | boolean | `false` | Sends traces. If the packages are missing, one warning goes into the action log and nothing else changes |
| `gen_ai` | boolean | `true` | `false` leaves out all `gen_ai.*` attributes and uses the plain span names. `avalon.*` stays |
| `metrics` | boolean | `false` | Writes a file for Prometheus; separate from tracing |
| `endpoint` | string | `http://127.0.0.1:4318/v1/traces` | Full address for traces, with the path |
| `service_name` | string | `avalon-scheduler` | `service.name` of the traces |
| `timeout_s` | integer | `5` | Seconds to wait for the backend |
| `venv` | string | `~/.local/opt/avalon-obs/otel-venv` | Python environment with the packages |

### Send to Tempo

Let Tempo receive OTLP over HTTP; the default `endpoint` then fits:

```yaml
distributor:
  receivers:
    otlp:
      protocols:
        http:
          endpoint: 127.0.0.1:4318
```

In Grafana, add Tempo as a data source and search with TraceQL, for example `{ span.gen_ai.agent.name = "reviewer" }` or `{ span.avalon.quest.id = "<card id>" }`.

### Send to another backend

Set `endpoint` to its OTLP/HTTP traces address, usually ending in `/v1/traces`. If it needs a key, do not write it into the file: the exporter
reads the standard variable `OTEL_EXPORTER_OTLP_HEADERS` from the environment of the scheduler. Or send to an OpenTelemetry Collector on
your machine and let it forward. Traces that leave your machine contain card ids, model names, token counts and costs.

## Spans

| Span | Name | `gen_ai.operation.name` |
|---|---|---|
| The card, parent of all others | `invoke_workflow quest` | `invoke_workflow` |
| A model call (build, review, plan, …) | `invoke_agent <role>` | `invoke_agent` |
| A `test`, `verify` or `deploy` step whose command was started | `execute_tool <step>` | `execute_tool` |
| Any other step | `step <step>` | none |

Our choices, where the conventions leave room:

- The card is the workflow. Its name is `quest` for every card, so that tools can group them; the card is in `avalon.quest.id`.
- A step that ended before its command started, for example a deploy whose merge was undone first, is not a tool run: it is `step deploy`.
  The same goes for a deploy step that got no further than the tests before the deploy.
- A `build` or `review` step has no operation either: the model call inside it has its own span, and would be counted twice.
- Cost is only `avalon.cost.equiv_usd`. The conventions have no cost attribute.

## The mapping table

`ATTRIBUTES` in `orchestration/observability.py` is the only place with attribute names. When the conventions rename one, change that line.

| Attribute | Value |
|---|---|
| `gen_ai.provider.name` | `claude` → `anthropic`, `codex` → `openai`, `grok` → `x_ai`, `aistudio` → `gcp.gemini`, `gemini` and `agclaude` (through Antigravity) → `gcp.gen_ai`. Another vendor keeps its Avalon id |
| `gen_ai.agent.name` | `builder`, `reviewer`, `planner`; otherwise the name of the step. On the span of the card: `quest`, because the conventions have no other attribute for the name of a workflow |
| `gen_ai.response.model` | The model, when the vendor's tool reported it (`model_source` is `reported`) |
| `gen_ai.request.model` | The model in all other cases. Neither is set when `model_source` is `default`: no model is known |
| `gen_ai.usage.input_tokens` | All input, with cache reads and writes |
| `gen_ai.usage.output_tokens` | All output, with thinking |
| `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_write.input_tokens` | The cached part of the input |
| `gen_ai.tool.name` | The step: `test`, `verify` or `deploy` |
| `avalon.usage.*_tokens` | `input`, `output`, `thinking`, `cache_read`, `cache_write`: kinds that do not overlap |
| `avalon.provider`, `avalon.model`, `avalon.model_source` | As recorded by Avalon |
| `avalon.quest.id`, `.grade`, `.final_step` | The card |
| `avalon.step`, `.round`, `.actor`, `.outcome`, `.seconds`, `.plan`, `.exit` | The step or call |

A value that is not known gives no attribute.

## Version of the conventions

The GenAI conventions have the status Development: names can still change. The names here are written for
[version **0.1.0**](https://github.com/open-telemetry/semantic-conventions-genai/releases/tag/v0.1.0) of the separate GenAI conventions.
Every `gen_ai.*` name and value of the table was compared with that release on **2027-01-01** (`checked` in `GENAI_SPEC`, next to the table).
For a newer version, compare them again with `model/gen-ai/registry.yaml` of that release, then change `version`, `url`, `checked` and this section.
