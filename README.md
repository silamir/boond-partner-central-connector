# Boond Partner Central Connector

[![Maintainability](https://qlty.sh/badges/e5a7e779-0f43-4510-844c-6958ee0590a1/maintainability.svg)](https://qlty.sh/gh/silamir/projects/boond-partner-central-connector)
[![Code Coverage](https://qlty.sh/badges/e5a7e779-0f43-4510-844c-6958ee0590a1/coverage.svg)](https://qlty.sh/gh/silamir/projects/boond-partner-central-connector)

Open-source bridge between [BoondManager](https://www.boondmanager.com/) and
[AWS Partner Central](https://aws.amazon.com/partners/partner-central/) (ACE
co-selling), with human validation in Boond and an example agent built on
Claude.

> **Status: early releases.** The code comes from Silamir's internal co-sell
> agent, with everything specific to Silamir taken out. Docstrings and
> comments are in English. The prompt and tool descriptions read by Claude and
> the exception messages are in French, and so are the texts written in Boond
> for salespeople, by default (`Settings.texts` replaces them).

## What it does

- **Match accounts**: link Boond companies and opportunities to Partner
  Central opportunities and leads, with a confidence score.
- **Draft ACE opportunities** from Boond opportunities that involve AWS, and
  write them to ACE only after two human validations: one in Boond, then the
  approval requested by the AWS Partner Central MCP server.
- **Bring Partner Central leads into Boond** without duplicates.
- **Cross prospects and AWS enrichment**: read the Partner Central customer
  accounts (account mapping) and attach each one to its Boond company, through
  its partner identifier (`BOOND-CSOC<id>` by default). A company that AWS
  finds promising (account planning, an eligible program, a high solution
  score) shows in the account map as « Compte AWS à activer ». The AWS
  enrichment of each account, and of each lead already in Boond, is posted on
  the Boond company as a dated note, then again only when it changes. These
  notes write nothing to Partner Central and need no validation.
- **Send Boond companies to Partner Central** as customer accounts, by batch
  (companies in the Boond states of `Settings.push_company_states`, for example
  Prospect and Client). A salesperson validates each batch in Boond, then
  confirms in Boond the exact list of accounts to create. The AWS Partner
  Central agent cannot create customer accounts, so this second validation is
  given in Boond and the connector then calls `CreateCustomerAccount` itself:
  the only direct write to Partner Central, checked by the guardrail tests.
- **Or keep customer accounts aligned with no validation**
  (`Settings.push_automatic`, off by default). A partner that decides so gets the
  missing accounts created and the changes of name, website and country in Boond
  carried over at each run, with a report in Boond. Likely duplicates are held
  back, values that already differ are listed rather than overwritten, and
  nothing is deleted. This covers customer accounts only: opportunities always
  keep their two validations.
- **Turn Boond leads into Partner Central prospects** (`Settings.prospect_states`,
  empty by default). An AWS opportunity still in one of these Boond states is
  matched with the prospects AWS already knows: a sure match is linked, an
  uncertain one is asked in Boond. With `Settings.prospects_automatic` (off by
  default), a lead that matches nothing is **created as a prospect with no
  validation**: the company, and the name, e-mail and job title of its contact, are
  sent to AWS, and a Boond note says exactly what was sent. Partner Central cannot
  delete a prospect. The AWS enrichment and the recommended next step are then
  noted on the Boond opportunity. Once the lead is qualified in Boond, it is
  proposed for ACE as any other opportunity, with both validations.
- **Report AWS invitations**: an engagement invitation received and not yet
  accepted (opportunity, lead or account plan) is matched with a Boond company,
  and an opportunity when it can be, then noted once in Boond with its expiry
  date. Accepting it stays with a person, in Partner Central.
- **Watch pipeline hygiene**: stage and date gaps between Boond and ACE,
  amounts of another order of magnitude (`Settings.amount_ratio`), dormant
  opportunities, and an account map with each account's next co-sell action,
  its Boond managers and the date of its last status change. A fix validated in
  Boond is written to ACE after the same two validations.
- **Example agent**: Claude on Amazon Bedrock drives these tools. It reads
  Boond and Partner Central, and its only write is a proposal posted in Boond
  for a salesperson to validate.

## How it works

```mermaid
flowchart LR
    agent["Example agent<br/>(Claude loop)"]
    claude["Claude Opus 5.5<br/>on Amazon Bedrock"]
    gateway["AgentCore Gateway"]
    mcp["BoondManager<br/>MCP server"]
    boondapp[("BoondManager")]
    table[("DynamoDB<br/>links and proposals")]
    selling["Partner Central<br/>Selling API"]
    pcagent["AWS Partner Central agent<br/>(Partner Central MCP server)"]
    sales(["Salespeople"])
    agent --> claude
    agent -- "SigV4" --> gateway --> mcp --> boondapp
    agent --> table
    agent -- "reads" --> selling
    agent -- "writes, after both validations" --> pcagent
    sales -- "validate or refuse in Boond" --> boondapp
```

The agent reads Boond and Partner Central, and its only write of its own is a
proposal posted in Boond. Nothing reaches ACE before a salesperson has said yes
twice:

```mermaid
flowchart TD
    trigger["Run: nightly sync, weekly digest,<br/>Partner Central event or a question"] --> read["Claude reads Boond and Partner Central"]
    read --> note["Proposal posted in Boond<br/>flag: ACE à valider"]
    note -- "salesperson: ACE validé" --> prepare["Next run: the AWS Partner Central agent<br/>prepares the exact write"]
    note -- "salesperson: ACE refusé + reason" --> closed["Proposal closed, reason kept"]
    prepare --> confirm["Write shown in Boond<br/>flag: ACE à confirmer"]
    confirm -- "salesperson: ACE confirmé" --> write["Written to ACE<br/>(new opportunity, submission to AWS, pipeline fix)"]
    confirm -- "salesperson: ACE refusé" --> closed
    write --> report["Result reported in Boond"]
```

Both diagrams are also exported as PNG in [docs/diagrams](https://github.com/silamir/boond-partner-central-connector/tree/main/docs/diagrams).

A new Partner Central lead takes the first validation only: once validated, it is
created in Boond. A prospect created from a Boond lead, and an automatic customer
account, take no validation, if the partner turned that on. A confirmation left unanswered for 47 hours expires, and the agent asks
again in a new note.

## Package layout

| Module | Role |
|---|---|
| `settings` | `Settings`: what belongs to the partner (name, Boond state to ACE stage map, solution, Boond AWS tool, account map scope, customer account prefix, prospect states, enrichment notes per run, amount gap ratio, `scope`, `texts`) |
| `texts` | Name of the agent, Boond flags, and every sentence written in a Boond action (`Settings.texts`) |
| `partner_central`, `partner_central_reader`, `fields` | Partner Central access (`PartnerCentralAccess`: region, catalog, optional role to assume) and paginated reads |
| `boond_records`, `boond_companies`, `matching` | Boond reads through MCP, and scoring of Boond records against Partner Central |
| `ace_candidates`, `ace_draft`, `ace_write` | Boond opportunities to declare, ACE drafts, ACE writes after both validations |
| `leads`, `lead_boond` | Partner Central leads, and their creation in Boond once validated |
| `prospect_leads`, `prospect_draft`, `prospect_plan` | Boond opportunities still leads, the prospect built from each one, and what to do with it: link, ask or create (read only) |
| `prospect_sync`, `prospect_tracking`, `prospect_notes` | Links and creations of prospects, their AWS enrichment requested once and noted on the Boond opportunity, and the notes posted only once |
| `scope` | Optional restriction of the proposals to some Boond managers, agencies or a flag (`Settings.scope`) |
| `hygiene`, `pipeline_write` | Pipeline gaps, and the update of ACE once a fix is validated |
| `account_map`, `account_sources`, `account_report`, `account_history` | Account map, its Markdown and JSON reports, and the status of each account over time (in the table) |
| `invitations` | AWS invitations waiting for an answer, noted once in Boond |
| `customer_accounts`, `enrichment_tracking`, `enrichment_snapshots` | Partner Central customer accounts, their AWS enrichment noted in Boond over time, and what was last noted (in the table) |
| `account_batches`, `account_push` | Boond companies sent to Partner Central as customer accounts, by batch: the candidates and the first validation, then the second validation and the write |
| `account_plan`, `account_issues`, `account_sync` | Customer accounts created and updated with no human validation, when the partner turned it on: the plan (read only), the accounts to check, then the writes |
| `mappings` | DynamoDB table of links and proposals |
| `review`, `review_queue`, `confirmation` | First validation (Boond flags) and second validation (Partner Central approval relayed through Boond) |
| `journal` | JSON run log, without client data |
| `agent.*` | Example agent: Claude loop (`agent.loop`), tools, prompt, clients of the Boond MCP gateway and of the AWS Partner Central agent |

## What you need

- **Python 3.13** and [uv](https://docs.astral.sh/uv/).
- **Boond**: the open-source
  [BoondManager MCP server](https://github.com/silamir/boondmanager-mcp-server),
  reached through an Amazon Bedrock AgentCore Gateway (requests signed with
  SigV4).
- **Partner Central**: an AWS account linked to Partner Central, or a role in
  that account that the agent can assume.
- **DynamoDB**: a table with keys `pk` (hash) and `sk` (range), and two global
  secondary indexes: `by-partner-central` (`sk`, `pk`) and `by-state`
  (`state`, `updated_at`).
- **Claude on Amazon Bedrock** for the example agent.

## Getting started

[Deploy it for your own company](https://github.com/silamir/boond-partner-central-connector/blob/main/docs/deploy.md) goes from the prerequisites to
the first validated proposal, with a minimal CloudFormation template.

Describe your partner once, then hand it to the agent's toolbox:

```python
from boond_partner_central.settings import Settings

settings = Settings(
    partner="Example Consulting",
    boond_states={28: "Qualified", 11: "Business Validation", 24: "Launched"},
    solution="Example Consulting migration services on AWS",
    aws_tool="aws",
)
```

`boond_states` maps each state of your Boond dictionary to an ACE stage;
states left out are not compared. Any object with `region`, `catalog`,
`partner_central_role_arn` and `partner_central_external_id` attributes
describes how to reach Partner Central (`PartnerCentralAccess`); leave the
role at `None` when the agent runs in the account linked to Partner Central.

## Run the example agent

`examples/run_agent.py` runs the example agent once from your machine. It is dry
by default: Claude reads Boond and Partner Central and reports what it would
propose, and nothing is written. Start with the `Sandbox` catalog.

**AWS resources**, besides the DynamoDB table above:

- an Amazon Bedrock AgentCore Gateway whose target is the BoondManager MCP
  server, with IAM (SigV4) inbound authorization;
- access to Claude Opus 5.5 and Claude Opus 5 (fallback on refusal) on Amazon
  Bedrock.

**Permissions** of the identity that runs the agent:

- `bedrock-mantle:CreateInference` on `anthropic.claude-opus-5-5` and
  `anthropic.claude-opus-5`;
- `bedrock-agentcore:InvokeGateway` on the Gateway;
- `dynamodb:GetItem`, `Query`, `PutItem` and `UpdateItem` on the table and its
  indexes;
- in the account linked to Partner Central, directly or through a role to
  assume: the policy in [docs/partner-central-policy.json](https://github.com/silamir/boond-partner-central-connector/blob/main/docs/partner-central-policy.json),
  limited to one catalog. Set the catalog in its conditions.

**Configuration**, in environment variables:

| Variable | Required | Meaning |
|---|---|---|
| `BOOND_GATEWAY_URL` | yes | MCP URL of the Gateway |
| `MAPPINGS_TABLE` | yes | DynamoDB table of links and proposals |
| `PARTNER_NAME` | yes | your company, as Claude names it |
| `AGENT_NAME` | no | name of the agent in Boond and for Claude (`Boond Co-sell Copilot`) |
| `BOOND_STATES` | yes | JSON map of Boond opportunity states to ACE stages, e.g. `{"28": "Qualified"}` |
| `PARTNER_SOLUTION` | no | solution declared in each ACE draft |
| `BOOND_AWS_TOOL` | no | Boond tool that marks an opportunity as involving AWS (`aws`) |
| `BOOND_VALIDATOR_RESOURCE` | no | Boond resource that validates new leads whose company is not in Boond |
| `PARTNER_CENTRAL_CATALOG` | no | `Sandbox` (default) or `AWS` |
| `PARTNER_CENTRAL_ROLE_ARN`, `PARTNER_CENTRAL_EXTERNAL_ID` | no | role to assume in the account linked to Partner Central |
| `AWS_REGION` | no | region of Bedrock, the Gateway and DynamoDB (`us-east-1`) |

AWS credentials come from the usual chain (`AWS_PROFILE`, environment, SSO).

```bash
uv sync
uv run python examples/run_agent.py synchro                # dry run
uv run python examples/run_agent.py conversation --question "Which ACE opportunities are late?"
uv run python examples/create_review_flags.py              # once, before the first write
uv run python examples/run_agent.py synchro --write        # carry over decisions, post proposals
uv run python examples/run_agent.py synthese               # weekly pipeline digest
```

Claude's answer goes to standard output, and the run's counters (proposals,
tool calls, tokens, writes) to standard error. With `--write`, the run first
carries over the decisions salespeople took in Boond since the last run, then
posts Claude's new proposals. To run it every night, call it from a scheduler,
or host the loop in Amazon Bedrock AgentCore Runtime as Silamir does.

## Installation

```bash
uv add boond-partner-central-connector    # or: pip install boond-partner-central-connector
```

## Development

```bash
uv sync
uv run pytest --cov
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

The tests run on fakes of Boond, Partner Central and Claude, with DynamoDB
simulated by moto: they need no AWS account. Coverage is kept at 100 %.

## License

[Apache License 2.0](https://github.com/silamir/boond-partner-central-connector/blob/main/LICENSE). See [NOTICE](https://github.com/silamir/boond-partner-central-connector/blob/main/NOTICE).
