# Deploy it for your own company

This guide takes a new AWS partner from nothing to a first dry run, then to
the first proposal validated in Boond. No change to the package is needed:
what belongs to you goes in `Settings` or in environment variables.

Work in the `Sandbox` catalog first. Nothing is written to Partner Central or
Boond until you pass `--write`, and nothing reaches Partner Central without
the two validations of a salesperson.

## 1. Before you start

### In Boond

- A technical account for the agent. The
  [BoondManager MCP server](https://github.com/silamir/boondmanager-mcp-server)
  acts with its rights, which are the real limit on what the agent can read
  and write.
- The IDs of your opportunity states (`setting.state.opportunity`
  dictionary), and the tool that marks an opportunity as involving AWS
  (`setting.tool` dictionary).
- The ID of the resource (person) who validates leads whose company is not in
  Boond yet.

### In AWS

- The AWS account linked to Partner Central. If the agent runs in another
  account, a role to assume in the linked one.
- Access to Claude Opus 5.5 and Claude Opus 5 on Amazon Bedrock.
- Region `us-east-1`: the AWS Partner Central agent answers only there.

## 2. Host the Boond MCP server

Run the image of the BoondManager MCP server on Amazon Bedrock AgentCore
Runtime, with the MCP protocol and IAM authorization. Its documentation has a
section on AgentCore Runtime. Settings that matter here:

| Variable | Value | Why |
|---|---|---|
| `MCP_HTTP_PORT` | `8000` | port AgentCore expects |
| `BOOND_HTTP_STATIC_AUTH` | `true` | the server acts with the technical account |
| `MCP_HTTP_INSECURE_STATIC_AUTH` | `1` | callers are already authenticated by IAM; never set it on a server reachable without IAM |
| `BOOND_MCP_DOMAINS` | `companies,contacts,opportunities,actions,flags,application` | co-sell domains only |
| `BOOND_MCP_OPERATIONS` | `read,create,update` | no deletion |

Keep the Boond credentials in AWS Secrets Manager and load them when the
container starts, rather than in the runtime's environment variables.

Note the ID of the runtime (`<name>-<10 characters>`).

## 3. Create the infrastructure

[`examples/infrastructure.json`](../examples/infrastructure.json) is a
CloudFormation template with the minimum: the DynamoDB table and its two
indexes, the AgentCore Gateway in front of the Boond MCP server, and a policy
for the identity that runs the agent.

```bash
aws cloudformation deploy --region us-east-1 \
  --stack-name boond-cosell \
  --template-file examples/infrastructure.json \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides BoondMcpRuntimeId=<runtime ID> \
    PartnerCentralRoleArn=<role in the linked account, or leave this line out>
aws cloudformation describe-stacks --region us-east-1 \
  --stack-name boond-cosell --query "Stacks[0].Outputs"
```

Attach the `AgentPolicyArn` policy to the identity that runs the agent. The
target of the Gateway must stay named `boond`: the connector calls its tools
as `boond___…`. The table is kept if you delete the stack.

## 4. Open Partner Central

Attach [`docs/partner-central-policy.json`](partner-central-policy.json) to
the identity that calls Partner Central:

- the agent itself, if it runs in the linked account;
- otherwise the role to assume. Let only the agent's identity assume it, with
  an external ID.

The policy is limited to the `Sandbox` catalog. For production, replace
`Sandbox` with `AWS` everywhere in it.

It allows `CreateEngagementInvitation`, which shares an opportunity with AWS
when it is submitted. IAM cannot restrict who receives the invitation: leave
the action out until you want submissions.

## 5. First dry run

```bash
export BOOND_GATEWAY_URL="<GatewayUrl output>"
export MAPPINGS_TABLE="<MappingsTable output>"
export PARTNER_NAME="Example Consulting"
export BOOND_STATES='{"28": "Qualified", "11": "Business Validation", "24": "Launched"}'
export PARTNER_CENTRAL_ROLE_ARN="<role ARN>"        # if there is one
export PARTNER_CENTRAL_EXTERNAL_ID="<external ID>"  # if there is one
uv sync
uv run python examples/run_agent.py synchro --limit 5
```

The other variables are in the [README](../README.md#run-the-example-agent).
Read what Claude would propose. If it finds no opportunity, check
`BOOND_AWS_TOOL` and the states first.

## 6. Names, flags and texts

`Settings.texts` holds the name of the agent, the names of the five Boond
flags, and every sentence the connector writes in a Boond action. Defaults
are in French; replace only what differs:

```python
from boond_partner_central.settings import Settings
from boond_partner_central.texts import FlagNames, Texts

texts = Texts(
    agent="Example Co-sell",
    flags=FlagNames(pending="AWS to review", validated="AWS approved"),
    decide="Replace the flag “{pending}” with “{validated}” or “{refused}”.",
)
settings = Settings(partner="Example Consulting", boond_states={28: "Qualified"}, texts=texts)
```

Give the same texts to the two objects that need them:

```python
queue = BoondReviewQueue(gateway, settings.texts)
async with partner_central_agent(access, aws, settings.texts.agent) as assistant:
    ...
```

- Each text is a template. It may use `{agent}`, the five flags (`{pending}`,
  `{validated}`, `{refused}`, `{to_confirm}`, `{confirmed}`) and the fields of
  its default value, listed in
  [`texts.py`](../src/boond_partner_central/texts.py). An unknown field is
  refused when the settings are built.
- **Do not rename flags while decisions are pending.** The connector looks
  them up by name: a decision left on an old flag would not be read.
- With the example script, set `AGENT_NAME` for the name. For the rest, edit
  `settings_from_environment`, and pass your texts to `BoondReviewQueue` in
  `create_review_flags.py`.

Still in French, whatever the texts: Claude's prompt and answers, the account
map report, the description of an AWS enrichment and the reasons of a company
match.

## 7. First proposal

```bash
uv run python examples/create_review_flags.py        # once
uv run python examples/run_agent.py synchro --limit 5 --write
```

1. Open one of the Boond actions posted, and replace its flag with your
   decision.
2. Run the same command again. The write is prepared, and what Partner
   Central will write comes back in a second Boond action.
3. Confirm it, run again, and check the result in the `Sandbox` catalog.

## 8. Go to production

- Set `PARTNER_CENTRAL_CATALOG=AWS`, with the policy of step 4 changed.
- Use another table: the links of the `Sandbox` catalog mean nothing in the
  `AWS` one.
- Run the agent on a schedule, at least once a day: a confirmation expires
  after 47 hours.
- Start small with `Settings.scope`: some Boond managers, agencies, or one
  flag.
