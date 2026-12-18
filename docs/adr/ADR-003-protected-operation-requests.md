# Protected operation requests

Status: proposed; storage primitives implemented, runtime activation pending.

Store only authenticated ciphertext in a separate table, scoped by the composite
operation foreign key. The trusted caller must authorize tenant and integration
before invoking the repository. The protector must implement authenticated
encryption, bind the supplied context as associated data, and manage keys outside
the database. No plaintext or fallback protector is provided.

The caller commits metadata and protected bytes together before external I/O.
Existing references are not silently replaced. Reads verify the original hash.
PUBLIC receives no table privileges. This is application-level scoping, not RLS:
a privileged database role can access ciphertext across tenants. Production
activation requires a concrete audited protector, key rotation, authorization
wiring, retention policy and cross-tenant tests. Do not enable replay until these
conditions are satisfied.
