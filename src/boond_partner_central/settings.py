"""Settings specific to the AWS partner that uses the connector.

The shared code knows neither the partner's name nor its Boond dictionary: whoever
deploys the connector provides them here.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from boond_partner_central.ace_candidates import AWS_TOOL
from boond_partner_central.ace_draft import DEFAULT_SOLUTION
from boond_partner_central.customer_accounts import DEFAULT_PREFIX
from boond_partner_central.texts import DEFAULT_TEXTS, Texts


@dataclass(frozen=True)
class Scope:
    """Boond records that may receive a proposal (``boond_partner_central.scope``).

    Every criterion given must hold; within one criterion, one of the values is enough. An
    empty scope restricts nothing.
    """

    managers: tuple[int, ...] = ()
    """Boond resources in charge of the record (``mainManager``)."""
    agencies: tuple[int, ...] = ()
    """Boond agencies of the record."""
    flag: str | None = None
    """Name of a Boond flag that the record carries."""

    def __bool__(self) -> bool:
        return bool(self.managers or self.agencies or self.flag)


@dataclass(frozen=True)
class Settings:
    partner: str
    """Name of the AWS partner, quoted in Claude's prompt."""
    boond_states: Mapping[int, str]
    """ACE stage of each Boond opportunity state (``setting.state.opportunity`` dictionary).

    A state that is missing (not co-sell) is not compared with ACE. The states mapped to
    an open stage select the opportunities read for the account map.
    """
    solution: str = DEFAULT_SOLUTION
    """Partner solution declared in each ACE draft (``OtherSolutionDescription``)."""
    aws_tool: str = AWS_TOOL
    """Tool of the Boond ``setting.tool`` dictionary that marks an opportunity as involving AWS."""
    accounts_flag: str | None = None
    """If set, the account map reads only the Boond companies that carry this flag."""
    account_prefix: str = DEFAULT_PREFIX
    """Partner identifier of a customer account, before the Boond company ID.

    An account whose identifier follows it is linked to that Boond company with no matching.
    """
    scope: Scope = Scope()
    """Boond records that may receive a proposal: ACE declarations, matches and pipeline fixes.
    Empty: no restriction."""
    enrichment_notes_per_run: int = 100
    """Notes of AWS enrichment posted in Boond by one run, at most; the next run goes on."""
    amount_ratio: float = 10
    """Pipeline hygiene: a Boond amount and twelve months of ACE spend are reported as a gap
    when one is more than this many times the other. 0: amounts are never compared."""
    push_company_states: tuple[int, ...] = ()
    """States of the Boond ``setting.state.company`` dictionary whose companies are sent to
    Partner Central as customer accounts, after two validations per batch
    (``boond_partner_central.account_batches``). Empty: no company is proposed."""
    push_batch_size: int = 40
    """Companies per batch: one Boond action validates them all."""
    push_batches_per_run: int = 5
    """New batches proposed by one run, at most."""
    push_automatic: bool = False
    """Create and update the customer accounts with no human validation
    (``boond_partner_central.account_sync``) instead of proposing batches. The partner's own
    decision, for customer accounts only."""
    push_creations_per_run: int = 500
    """Customer accounts created by one automatic run, at most; the next run goes on."""
    prospect_states: tuple[int, ...] = ()
    """Boond opportunity states of a lead: an AWS opportunity in one of them is a Partner Central
    prospect, not an ACE opportunity (``boond_partner_central.prospect_leads``). They must map to
    an open stage in ``boond_states``. Empty: no prospect, every AWS opportunity goes to ACE."""
    prospects_automatic: bool = False
    """Create the prospects with no human validation (``boond_partner_central.prospect_sync``):
    the company and the name, e-mail and job title of the contact are sent to AWS. The partner's
    own decision, for prospects only. Without it, leads are only linked to known prospects."""
    prospects_per_run: int = 50
    """Prospects created by one run, at most; the next run goes on."""
    texts: Texts = DEFAULT_TEXTS
    """Name of the agent, Boond flags and texts of the Boond actions. Give the same ones to
    ``BoondReviewQueue`` and ``partner_central_agent``."""
