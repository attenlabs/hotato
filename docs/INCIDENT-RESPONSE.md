# Incident response

How Attention Labs handles a security or availability incident in the hosted
team console and in what we publish (the `hotato` package, its container
images and this repository). It is our process: who does what, how fast, who
we tell, and how we learn from it. Vulnerability reports from outside start in
[`SECURITY.md`](../SECURITY.md) and enter this process once confirmed.

## What counts as an incident

Any event that harms, or credibly threatens, the confidentiality, integrity or
availability of customer data or of the hosted console, or the integrity of a
release. Examples: unauthorised access to a workspace, a leaked credential or
signing identity, a tampered release artifact, data exposed across tenants,
lost recordings, or the hosted console down for customers.

## Severity levels

| Level | Meaning | Examples | Response starts |
|---|---|---|---|
| SEV1 | Customer data exposed or altered, or a release compromised | cross-tenant read, leaked database credentials, a malicious package or image published | immediately, any hour |
| SEV2 | Credible threat to customer data, or the hosted console unusable for most customers | exploitable vulnerability with no evidence of use, full outage, failed backups | within 4 hours |
| SEV3 | Limited impact, workaround exists | one feature down, degraded latency, a low-severity vulnerability | next business day |

When unsure, pick the higher level; it can be lowered later, with the reason
written in the incident record.

## Roles

One person can hold more than one role in a small incident; in a SEV1 the
incident lead and the communications lead are different people.

- **Incident lead**: owns the incident from declaration to close; decides
  severity, containment and when to escalate; keeps the timeline.
- **Technical responders**: investigate, contain and fix, and keep evidence
  (logs, audit-log exports, database snapshots) before changing anything.
- **Communications lead**: writes every customer, status and regulator notice,
  and gets the incident lead's approval before it goes out.
- **Executive sponsor**: a founder; approves customer-facing statements in a
  SEV1 and any notice to a regulator.

## Timeline

| Phase | What happens | SEV1 target | SEV2 target |
|---|---|---|---|
| Detect and declare | Alert, report or observation is triaged; an incident record is opened with a severity and a lead | 1 hour | 4 hours |
| Contain | Stop the harm: revoke credentials or tokens, block access, take a release down (yank from PyPI, delete the image tag), roll back | 4 hours | 24 hours |
| Assess | Which customers, which data, what time window, from the audit log and infrastructure logs | 24 hours | 72 hours |
| Notify | Affected customers told what happened, what data, what we did, what they should do | within 72 hours of confirming customer data was affected | as for SEV1 when customer data is affected |
| Eradicate and recover | Root cause removed, service restored, secrets rotated, fixed release published | as soon as safe | as soon as safe |
| Post-mortem | Written and shared (below) | within 5 business days of close | within 10 business days |

## Communication

- **Inside the team**: one incident channel per incident; every decision and
  action goes into the incident record with a UTC time.
- **Customers**: affected workspace owners by email, from the
  communications lead. Where a customer contract sets a shorter notice period,
  that period applies.
- **Regulators**: where a law requires it (for example the 72-hour GDPR
  personal-data breach notice), the executive sponsor files it, with counsel.
- **Public**: a compromised release gets a GitHub Security Advisory and a
  CHANGELOG entry naming the affected versions and the fixed one.
- **Reporters**: whoever reported the issue is kept updated as `SECURITY.md`
  describes.

Notices state what we know, what we do not know yet, and when the next update
comes. They never guess at a cause or a scope we have not confirmed.

## Post-mortem

Blameless: the aim is to fix systems, not to find someone at fault. Every SEV1
and SEV2 gets one, using this template:

```markdown
# Post-mortem: <short title>  (SEVn, <date>)

## Summary
What happened, the impact, and how long it lasted, in three sentences.

## Impact
Customers and data affected; duration; what customers had to do.

## Timeline (UTC)
Detection, declaration, each containment and recovery step, close.

## Root cause
The chain of causes, technical and process.

## What went well / what went badly

## Actions
| Action | Owner | Due | Ticket |
|---|---|---|---|
```

Actions are tracked to completion; the incident lead closes the incident only
once every SEV1 action has an owner and a date.

## Practice

We plan to walk through one scenario a quarter (for example a leaked API token, or
a tampered image tag) using this document, and to fix whatever the walk-through
shows is missing.
