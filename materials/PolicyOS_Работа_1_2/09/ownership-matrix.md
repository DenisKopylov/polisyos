# 09.03 · Local ownership matrix

Synthetic owners A and B share cell 1. C uses cell 2. A also moves to cell 2 in the CAS exercise. IDs are local to each independent fixture. Full event keys, timings, digests, profiles and inputs live beside this file in the named observations.json.gz files.

|Backend, owner, object|Read|List|Write|Delete|Digest or outcome|
|---|---|---|---|---|---|
|PostgreSQL A/1, same-local-id|own|one|insert and update|own, then none|sha256:ae62841dc6b465f50b2fefcbe1b695862b5b3fbacc38b457765a14fab1194754|
|PostgreSQL A/1 acting on B/1|empty|absent|foreign insert refused, update 0|0 affected|B data unchanged|
|PostgreSQL B/1, same-local-id|own|one|insert|preserved after A removal|sha256:ae62841dc6b465f50b2fefcbe1b695862b5b3fbacc38b457765a14fab1194754|
|PostgreSQL C/2, same-local-id|own|one|insert|preserved after A removal|sha256:ae62841dc6b465f50b2fefcbe1b695862b5b3fbacc38b457765a14fab1194754|
|PostgreSQL without scope|empty on new connection|refused on reused connection|not exercised|not exercised|current tenant absent|
|SQLite organization directory|matching membership|scoped heads|signed revisions|disable, history retained|snap903h|
|Tenant CAS A/1|own view|owner inventory|put|immutable|sha256:8888c91d550f4397e2354bcfd3ce203f3a5d9cb42808d2871450c66d489a2b45|
|Tenant CAS B/1|own view|owner inventory|put|immutable|sha256:8888c91d550f4397e2354bcfd3ce203f3a5d9cb42808d2871450c66d489a2b45|
|Tenant CAS A/2|own view|selected only|put|immutable|sha256:8888c91d550f4397e2354bcfd3ce203f3a5d9cb42808d2871450c66d489a2b45|
|Tenant CAS A/1 private|own view|owner inventory|put|immutable|sha256:2125fb6de80881949600e4b08e8a3f473936be15bbe2ce810c3a08d04dbdeab1|
|Tenant CAS A/2 private|own view|owner inventory|put|immutable|sha256:de2c66968e3d1b267ff8d32081c8efa5c4502ef2652a05084ad402952f0fcfe5|
|Tenant CAS A/2 import|own view|owner inventory|import verified|immutable|sha256:b726e963d89337d50041f3c622c477d33d0d701b894e14c385a87a3ae4396eb3|
|Tenant CAS C/2 private|own view|owner inventory|put|immutable|sha256:2a678950982e8da7458464aa7318a1cc5be7ec79bb32d8ef1afacc77b7c61a01|
|Single CAS root 00000000-0000-0000-0000-00000000000a/00000000-0000-0000-0000-0000000000ca|selected|default|put selected|immutable|sha256:f782746649336dddfa1cfb9ede34fdb76087ea8d3e397d24b3ceefdf1acd2710|
|Single CAS root 00000000-0000-0000-0000-00000000000a/00000000-0000-0000-0000-0000000000cb|selected|no foreign default|put selected|immutable|sha256:f782746649336dddfa1cfb9ede34fdb76087ea8d3e397d24b3ceefdf1acd2710|
|Single CAS root 00000000-0000-0000-0000-00000000000b/00000000-0000-0000-0000-0000000000ca|selected|no foreign default|put selected|immutable|sha256:f782746649336dddfa1cfb9ede34fdb76087ea8d3e397d24b3ceefdf1acd2710|
|Cursor a-cell-a, connector:dataset|own watermark|one, then empty|saved|own index entry only|sha256:c81fbbc33a63f377b02b6230555196025dc0451171f7b83cb1877e8c2d0ef036|
|Cursor a-cell-b, connector:dataset|own watermark|one, then empty|saved|own index entry only|sha256:134be6b3da3812a6e8057d3aa52b963e4e4653c17e3397035d98345b3e2936c8|
|Cursor b-cell-a, connector:dataset|own watermark|one, then empty|saved|own index entry only|sha256:b1e4459155783dde75119b2a5d71848df0843a653b373e52fa79fec2f759fac1|
|Cache A/1, A/2, B/1|own result|separate namespaces|own result|A/1 removed, others retained|same request|
|HTTP A/1 and B/1|200, 512 bytes each|own runs|fixture writes|immutable|sha256:429ade2f06d8d297307a7fec09b6f1e581fd1c8371386023b92410fa3cf7221c|
|HTTP foreign tenant or cell|404 for bytes and profile|hidden before pagination|unsigned selection 403|not exposed|run mismatch 403, missing identity 401|

## HTTP profile selectors

- test.http.shared_view.a_cell_a_one · sha256:dd4a46e0162e53d5997befbec8fa8cc4f7fb098f1b7f0422130142d4f907fde6
- test.http.shared_view.a_cell_a_two · sha256:49dfb136bb00b598fe6f37f5ce496ac060b5c0a40132d87beb5408ffcbf4657c
- test.http.shared_view.b_cell_a · sha256:61c3a52b0b14be0934ed7e46ee509780a0e4b9f849223570a451dfbd74c511f2
- test.http.shared_view.a_cell_b · sha256:41516a60f4588036b24c5f9622d2668601faf177671e1aa0046d911828bd5ee6

## Interpretation

The local PostgreSQL policy enforces the tenant predicate. Cell selection there is made by the registry. The HTTP and shared filesystem tests vary the cell for a fixed tenant. A selected view requires its own grant even for byte-identical contents. CAS has no mutable delete operation here. Mutable deletion was exercised through SQL, cursor and connector cache. The quota spans both cells of the same tenant. Only a first local claim can add a different description over unclaimed bytes by import. Exact replay verifies the same physical profile without charging storage twice.

Readbacks use rls903f, snap903h, web903c and fabric903g. Tests preserve raw claim and result references, including the two surviving database rows. The matrix describes those cases only.
