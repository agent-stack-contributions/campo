# Local model power and hardware-wear cost meter

Local language models do not have zero operating cost. Running local GPUs draws real
wall power and wears down expensive hardware. This proxy sits in front of any local
OpenAI-compatible model server (such as `llama-swap`, `llama.cpp`, `vLLM`, or `Ollama`),
measures the energy and active duration of each inference request, and attaches the
resulting USD cost to `response.usage.cost` and `response.usage.cost_details`.

Hermes reads `response.usage.cost` automatically and reports it to Paperclip as actual
per-run spend, so local models and hosted API models appear side by side in the same
cost ledger.

## How metering works

1. **GPU energy:** On NVIDIA hosts, the meter reads the hardware cumulative energy
   counter (`nvmlDeviceGetTotalEnergyConsumption`, in millijoules) via `pynvml`
   (`nvidia-ml-py`) or `libnvidia-ml.so.1` at the start and end of each request. If the
   counter resets during a request, that interval is excluded instead of producing a
   negative cost.
2. **Wall power and overhead:** Measured GPU energy plus optional
   `system_overhead_watts` is divided by `psu_efficiency` and multiplied by your
   configured `electricity_per_kwh` (converted by `currency_to_usd`).
3. **Hardware wear:** Active request duration is multiplied by your configured
   `hardware_allocation_per_hour` (or `hardware_cost / hardware_lifetime_hours`) and
   converted to USD.
4. **Concurrent requests:** Overlapping requests divide the shared GPU energy and
   hardware allocation across the active request count so costs are not double-counted.
5. **Honest fallback:** On hosts without NVIDIA energy counters, set `fallback_watts` if
   you want an estimated power draw. Leave `fallback_watts` unset to omit `usage.cost`
   when hardware energy cannot be measured.

## Configure and run

Copy [config.example.yaml](config.example.yaml) to a private path outside the checkout,
set your electricity tariff and hardware assumptions, and start the meter:

```sh
python3 -m control_plane.local_meter --config /path/to/local-meter.yaml
```

Point your Campo sandbox model entry at `listen_host:listen_port` instead of the raw
local server port. Both non-streaming JSON responses and streaming Server-Sent Events
(`text/event-stream`) are metered without modifying other endpoints such as
`/v1/models`.
