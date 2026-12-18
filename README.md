# Boond Partner Central Connector

Open-source bridge between [BoondManager](https://www.boondmanager.com/) and
[AWS Partner Central](https://aws.amazon.com/partners/partner-central/) (ACE
co-selling), with human validation in Boond and an example agent built on
Claude.

> **Status: under construction.** The code is being extracted from Silamir's
> internal co-sell agent. Until the first release, this repository only holds
> the project scaffolding.

## What it will do

- **Match accounts**: link Boond companies and opportunities to Partner
  Central opportunities and leads, with a confidence score.
- **Draft ACE opportunities** from Boond opportunities that involve AWS, and
  write them to ACE only after two human validations: one in Boond, then the
  approval requested by the AWS Partner Central MCP server.
- **Bring Partner Central leads into Boond** without duplicates.
- **Watch pipeline hygiene**: stage and date gaps between Boond and ACE,
  dormant opportunities, and an account map with each account's next co-sell
  action.
- **Example agent**: Claude on Amazon Bedrock drives these tools, and an
  evaluation suite replays reference cases on a fictitious world.

Boond is reached through the open-source
[BoondManager MCP server](https://github.com/silamir/boondmanager-mcp-server).

## License

[Apache License 2.0](./LICENSE). See [NOTICE](./NOTICE).
