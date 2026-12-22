# Boond Partner Central Connector

[![Maintainability](https://qlty.sh/badges/e5a7e779-0f43-4510-844c-6958ee0590a1/maintainability.svg)](https://qlty.sh/gh/silamir/projects/boond-partner-central-connector)
[![Code Coverage](https://qlty.sh/badges/e5a7e779-0f43-4510-844c-6958ee0590a1/coverage.svg)](https://qlty.sh/gh/silamir/projects/boond-partner-central-connector)

Open-source bridge between [BoondManager](https://www.boondmanager.com/) and
[AWS Partner Central](https://aws.amazon.com/partners/partner-central/) (ACE
co-selling), with human validation in Boond and an example agent built on
Claude.

> **Status: first release.** The code comes from Silamir's internal co-sell
> agent, with everything specific to Silamir taken out. Docstrings and
> comments are in English. The texts written in Boond for salespeople, the
> prompt and tool descriptions read by Claude, and the exception messages are
> in French.

## What it does

- **Match accounts**: link Boond companies and opportunities to Partner
  Central opportunities and leads, with a confidence score.
- **Draft ACE opportunities** from Boond opportunities that involve AWS, and
  write them to ACE only after two human validations: one in Boond, then the
  approval requested by the AWS Partner Central MCP server.
- **Bring Partner Central leads into Boond** without duplicates.
- **Watch pipeline hygiene**: stage and date gaps between Boond and ACE,
  dormant opportunities, and an account map with each account's next co-sell
  action. A fix validated in Boond is written to ACE after the same two
  validations.
- **Example agent**: Claude on Amazon Bedrock drives these tools. It reads
  Boond and Partner Central, and its only write is a proposal posted in Boond
  for a salesperson to validate.

## Package layout

| Module | Role |
|---|---|
| `settings` | `Settings`: what belongs to the partner (name, Boond state to ACE stage map, solution, Boond AWS tool, account map scope) |
| `partner_central`, `partner_central_reader`, `fields` | Partner Central access (`PartnerCentralAccess`: region, catalog, optional role to assume) and paginated reads |
| `boond_records`, `boond_companies`, `matching` | Boond reads through MCP, and scoring of Boond records against Partner Central |
| `ace_candidates`, `ace_draft`, `ace_write` | Boond opportunities to declare, ACE drafts, ACE writes after both validations |
| `leads`, `lead_boond` | Partner Central leads, and their creation in Boond once validated |
| `hygiene`, `pipeline_write` | Pipeline gaps, and the update of ACE once a fix is validated |
| `account_map`, `account_sources`, `account_report` | Account map and its Markdown report |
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

## Installation

```bash
uv add "boond-partner-central-connector @ git+https://github.com/silamir/boond-partner-central-connector@v0.1.0"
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

[Apache License 2.0](./LICENSE). See [NOTICE](./NOTICE).
