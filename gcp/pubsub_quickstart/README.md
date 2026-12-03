# Overview

This project sets up **Pub/Sub subscriptions that Datadog reads** for an existing Datadog GCP integration. It currently supports:

- Resource change collection: a Pub/Sub topic and the `export-asset-changes-to-datadog` subscription in a hub project, Cloud Asset feeds for the selected folders and projects, and turning on resource change collection for the integration's account

New customers get the same setup as an optional step of the integration quickstart (`gcp/integration_quickstart`). Both scripts use `gcp_shared/pubsub_streams.py`.

The produced executable is intended to run in a [Google Cloud Shell](https://cloud.google.com/shell/docs/using-cloud-shell) environment.

For development purposes, the script can also be run locally (assuming you have the [gcloud CLI](https://cloud.google.com/sdk/docs/install) set up).

During final testing, upload the executable to Google Cloud Shell and run it there.

---

# Development

### Dev Setup

See instructions in the main `gcp/` folder.

### Testing

Run all tests from the `pubsub_quickstart` folder:

```bash
PYTHONPATH=src:../shared/src python -m pytest tests/ --tb=short
```

### Build / Ship

From the `gcp/` folder, run:

```bash
bash pubsub_quickstart/build.sh
```

# Execution

The script is started from the Datadog GCP integration page, which shows a "setup script" snippet to copy into Google Cloud Shell. Once it runs, the script connects to Datadog and reports back to that page, where the setup continues.

The selections it receives from the page must include the existing account's `service_account_email` and `service_account_reference_id`, the `projects` and `folders` to cover, and a `pubsub_streams` list.
