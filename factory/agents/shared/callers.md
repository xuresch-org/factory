- When the change removes or reverses a behaviour (a refusal, a block, a
  default, a fallback), changes a contract (a signature, a stored value, an
  error shape, a route, a field it makes optional) or changes a shared
  helper, search the whole repo for its callers, automation and tests:
  `scripts/`, schemas and manifests, Docker and CI files, e2e tests, docs,
  web callers, and tests and fixtures that assert the old behaviour, for
  example by its error message. A search is where the list starts, not proof
  it is complete. Write each hit down with what happens to it: it changes,
  and what covers it, or it stays, and why. Otherwise the gate and the
  reviews find them one round at a time.
