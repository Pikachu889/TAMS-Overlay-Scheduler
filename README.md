# TAMS: Token-Aware Multipath Scheduling for Rate-Limited Overlay Networks

## Project Purpose

Modern distributed applications often tunnel data through third-party HTTP/REST APIs (such as Discord webhooks), effectively building Application-Layer Overlay Networks. Standard Transport Layer (L4) schedulers are "application-blind" to Layer 7 (L7) server-side rate limits. When concurrent data chunks exhaust an endpoint's token quota, the server returns `HTTP 429 Too Many Requests`. Naive multipath schedulers stall on these blocked routes, causing severe **Head-of-Line (HoL) blocking** and leaving healthy API paths idle.

**TAMS** is a proposed L7 scheduler designed to solve this. It actively tracks virtual token buckets via HTTP response headers (`X-RateLimit-Remaining`, `X-RateLimit-Reset-After`), predictively dispatches binary chunks to the healthiest endpoints, and instantly reroutes blocked chunks upon encountering a `429` error. This project aims to empirically demonstrate TAMS' superiority over a static Round-Robin baseline in terms of Aggregate Goodput, API Penalty Rate, and overall transfer time.

## ⚠️ Security & Configuration Note

**Webhook URLs are strictly confidential.** They grant direct posting access to the associated Discord channels.

- Do **not** commit your actual webhook URLs to this repository.
- Store your URLs locally in a `config.json` file.
- Ensure `config.json` is listed in your `.gitignore`.
- A `config.example.json` is provided in the repository as a template for required fields.

## Phase 1 Status: Infrastructure & Endpoint Setup

**Status: [In Progress / Complete]** *(Select the appropriate status)*

- [x] **Overlay Nodes Established:** Created isolated Discord channels and generated distinct webhook URLs to serve as rate-limited L7 overlay endpoints.
- [x] **Version Control Initialized:** Set up the `TAMS-Overlay-Scheduler` repository with modular project architecture.
- [x] **Local Configuration Secured:** Implemented `.env` / `config.json` structure for webhook storage, complete with `.gitignore` protections and a `config.example.json` fallback.
- [x] **Directory Structure Prepared:** Initialized the skeleton for the modular Python software pipeline (Phase 2), including files for chunking, endpoint adaptation, scheduling logic (Baseline & TAMS), telemetry, and visualization.

*(Next up: Phase 2 - Implementing the asynchronous Python software pipeline and scheduling algorithms).*
