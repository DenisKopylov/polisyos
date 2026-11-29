# Data Forge Pipeline Schema Facade

Use `polisyos.data_forge.kernel.schemas` for new callers. It owns the schema
registry, evolution rules, and migration graph. This compatibility module
forwards the same `CompatibilityMode`, `SchemaRegistry`, and `SchemaVersion`
objects.

The alias remains available through the later of the next minor release after
the published notice and 90 days after that notice. The release fragment is
pending publication. Record the actual notice and sunset dates in
`architecture/shims.toml` during release preparation.
