# Rights interchange

For 0.3.0 manifests, Forge validates the packaged Rights schema and delegates
policy to the installed mncs_rights_provenance package. Missing evaluator
support yields UNKNOWN, which blocks enforced use. The default 0.2 drafts
and legacy 0.1 and 0.2 assessments retain their historical behavior.

The existing manifest_identity field addresses the complete Forge-local
JSON document. rights_release_projection.identity is the Rights-owned
manifest digest excluding identity and signature fields. Do not compare
these two values. A declared identity must match the Rights digest.
The policy result covers manifest declarations and graph integrity.
External files and evidence references are not verified by this call.

Forge license evidence 0.3.0 is a separate record family. Commons accepts
a matching subject and verifies the source and content digests under the
Forge-local encoding. The retained observation remains UNKNOWN.

To exercise the full adapter from a sibling checkout, add
../mncs-rights-provenance/src to PYTHONPATH and run pytest on
tests/test_rights_interop.py. The example and schema are copies of
examples/v0.3/manifest-with-lineage.json and
schemas/v0.3/mncs-rights-manifest.schema.json in Rights.
