"""Auto-apply: fill and submit job applications without human interaction.

apply_identity  candidate dossier (resume-derived + apply_identity.json)
providers       ATS detection + apply-URL construction, by board
resolve         saved job URL → the employer's real application page
browser         one hardened Playwright session, shared profile
form            page → flat field list (labels, options, required, uploads)
mapping         candidate data → a value for every field (+ the refusal rules)
engine          documents → resolve → fill → submit, with a run log per job
batch           the queue runner behind --auto-apply / /autoapply
"""
