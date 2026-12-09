# Overview
This project installs the Azure cloud infrastructure for Datadog's Automated Azure Log Forwarding product. 

For end users, the produced executable will run in an [Azure Cloud Shell](https://learn.microsoft.com/en-us/azure/cloud-shell/get-started/classic?tabs=azurecli) in bash mode. 

For development, you can run the script locally (assuming you have Azure CLI setup). 

During final testing, you should upload the executable into Azure Cloud Shell and run it there. 

# Development
### Dev Setup
See instructions in main `azure` folder

### ARM/Bicep Templates
The infrastructure can also be deployed directly via `az CLI` using the ARM/Bicep templates in
`bicep/`, without going through the packaged installer script. See
[bicep/README.md](bicep/README.md) for setup and `az deployment mg create` instructions.

### Testing
Run all tests from the `azure` folder:
```bash
python -m pytest logging_install/tests/ --tb=short
```

### Build/Ship
Run from the `azure` folder:
Zip app into a single executable file `dist/azure_logging_install.pyz`

```bash
logging_install/build.sh
```

### Execution
Usage
```bash
usage: 
./azure_logging_install.pyz [-h]
  --control-plane-region CONTROL_PLANE_REGION \
  --control-plane-subscription CONTROL_PLANE_SUBSCRIPTION \
  --control-plane-resource-group CONTROL_PLANE_RESOURCE_GROUP \
  --monitored-subscriptions MONITORED_SUBSCRIPTIONS \
  --datadog-api-key DATADOG_API_KEY \
  [--datadog-site {datadoghq.com,datadoghq.eu,ap1.datadoghq.com,ap2.datadoghq.com,us3.datadoghq.com,us5.datadoghq.com,ddog-gov.com}] \
  [--resource-tag-filters RESOURCE_TAG_FILTERS] \
  [--resource-provider-configs RESOURCE_PROVIDER_CONFIGS] \
  [--pii-scrubber-rules PII_SCRUBBER_RULES] \
  [--datadog-telemetry] \
  [--log-level {DEBUG,INFO,WARNING,ERROR}]

Azure Log Forwarding Orchestration Installation Script

options:
  -h, --help            show this help message and exit
  --control-plane-region CONTROL_PLANE_REGION
                        Azure region for the control plane (e.g., eastus, westus2) (required)
  --control-plane-subscription CONTROL_PLANE_SUBSCRIPTION
                        Subscription ID where the control plane will be deployed (required)
  --control-plane-resource-group CONTROL_PLANE_RESOURCE_GROUP
                        Resource group name for the control plane (required)
  --monitored-subscriptions MONITORED_SUBSCRIPTIONS
                        Comma-separated list of subscription IDs to monitor for log forwarding (required)
  --datadog-api-key DATADOG_API_KEY
                        Datadog API key (required)
  --datadog-site {datadoghq.com,datadoghq.eu,ap1.datadoghq.com,ap2.datadoghq.com,us3.datadoghq.com,us5.datadoghq.com,ddog-gov.com}
                        Datadog site (default: datadoghq.com)
  --resource-tag-filters RESOURCE_TAG_FILTERS
                        Comma separated list of tags to filter resources by
  --resource-provider-configs RESOURCE_PROVIDER_CONFIGS
                        Per-resource-provider log forwarding overrides as JSON, e.g. '{"logs_enabled_default": true, "providers": [{"namespace": "Microsoft.Web", "logs_enabled": false}]}'
  --pii-scrubber-rules PII_SCRUBBER_RULES
                        YAML formatted list of PII Scrubber Rules
  --datadog-telemetry   Enable Datadog telemetry
  --log-level {DEBUG,INFO,WARNING,ERROR}
                        Set the log level (default: INFO)
```

Sample
```bash
./azure_logging_install.pyz \
  -mg "/providers/Microsoft.Management/managementGroups/Azure-Integrations-Mg" \
  --control-plane-region eastus \
  --control-plane-subscription 0b62a232-b8db-4380-9da6-640f7272ed6d \
  --control-plane-resource-group datadog_control_plane \
  --monitored-subscriptions "0b62a232-b8db-4380-9da6-640f7272ed6d,34464906-34fe-401e-a420-79bd0ce2a1da" \
  --datadog-api-key <DD_API_KEY> \
  --datadog-site datadoghq.com \
  --resource-tag-filters "datadog:true" \
  --log-level DEBUG
```


Execute the script during dev/test
```bash
python -m azure_logging_install [args] 
```