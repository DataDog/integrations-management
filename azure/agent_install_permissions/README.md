# Azure Agent Install Permissions

Grants a Datadog app registration the Azure permissions Datadog needs to install, update and remove the Datadog Agent VM extension, and run commands, on virtual machines. Run it in Azure Cloud Shell as a user who can assign roles; the Datadog page generates the command.

## What it does

1. **`login`**: checks you're signed in to the app registration's tenant (`TENANT_ID`).
2. **`preflight`**: finds the app registration's service principal in that tenant. Then, on each subscription, checks whether you can assign roles (`Microsoft.Authorization/roleAssignments/write`) and create custom roles (`Microsoft.Authorization/roleDefinitions/write`), and whether the app registration already has access.
3. **`role`**: creates or updates the **Datadog Agent Installation** custom role, which allows only:
   - `Microsoft.Compute/virtualMachines/extensions/write`, `.../extensions/delete`, `.../runCommand/action`
   - `Microsoft.Compute/virtualMachines/read`, `.../extensions/read`, `.../instanceView/read`
   - `Microsoft.Compute/locations/publishers/artifacttypes/types/versions/read`, `Microsoft.Compute/locations/operations/read`

   If the role already allows all of this and covers a subscription, it's used there even if you can't create or change roles. Where it doesn't and you can't create roles, or Azure doesn't let you read the role, the script offers the built-in **Virtual Machine Contributor** role instead, after a warning that it grants much more (including deleting VMs). It's used only if you answer `y`.

   A tenant has one **Datadog Agent Installation** role, shared by every subscription it was granted on. Azure lets you change it only if you can write custom roles on all of them. If you can't, the script names the other subscriptions, says who should run their own command instead, and then makes the same offer for the subscriptions the role doesn't cover yet. Subscriptions where Datadog already uses the role count as failed if it lacks an action above and can't be updated.
4. **`assign`**: assigns the role to the app registration on each subscription that doesn't have it yet.
5. **`done`**: tells Datadog the grant finished.

Progress for each step is reported to Datadog under `WORKFLOW_ID` (workflow type `azure-agent-install-permissions`). Running it again is safe: it resets the role to the permissions above and grants access only where it's missing.

## Usage

```bash
CLIENT_ID="app-registration-client-id" \
TENANT_ID="tenant-id-or-domain" \
SUBSCRIPTIONS="sub-id-1,sub-id-2" \
DD_API_KEY="your-api-key" \
DD_APP_KEY="your-app-key" \
DD_SITE="datadoghq.com" \
WORKFLOW_ID="uuid-from-datadog-ui" \
python3 azure_agent_install_permissions.pyz
```

`TENANT_ID` is the tenant stored for the app registration in Datadog: a tenant ID, or a custom domain such as `contoso.onmicrosoft.com`. `SUBSCRIPTIONS` is the list of subscriptions the Datadog Azure integration monitors for the app registration; the Datadog page passes it in, and the script never looks for subscriptions on its own. It grants access on each subscription it can and reports the rest as failed with the reason.

The command contains your Datadog API and application keys, so don't share it. Anyone else who needs to run the script should get their own command from the Datadog page.

Download the `.pyz` and run it as above rather than piping it into `python3`, so the Virtual Machine Contributor prompt can read your answer.

## Development

```bash
cd azure
python -m pytest agent_install_permissions/tests
bash agent_install_permissions/build.sh   # writes agent_install_permissions/dist/azure_agent_install_permissions.pyz
```
