"""Replay a correction on a deliberately tiny, synthetic decision history."""
import json, runpy, tempfile
from pathlib import Path

def experiment(folder, before, kind):
    f = runpy.run_path("tests/unit/scientist/validation/test_decision_validity_service.py")
    cas = f["FileSystemCAS"](folder)
    store = cas.for_tenant("tenant-world-correction","cell-world-correction")
    service = f["DecisionValidityService"](store)
    def item(key, kind, profile, inputs=None):
        opts = f["PutOptions"](kind=kind, media_type="application/json",
            schema=f["SchemaInfo"](name=profile,version="1.0" if inputs is None else "3.4"),
            **({"inputs":inputs} if inputs else {}))
        return store.put_json(key, opts, return_selected_profile=True)
    old,new,other = (item({"revision": rev},"fixture.data_snapshot","fixture.data_snapshot") for rev in ("previous","corrected","independent"))
    def register(name, source):
        key = "data_snapshot:" + str(source.artifact_id)
        dep = f["DecisionDependencyRef"](kind=f["DecisionDependencyKind"].DATA_SNAPSHOT,key=key,artifact_id=str(source.artifact_id))
        envelope = f["DecisionValidityEnvelope"](decision_lineage_key=name,policy_fingerprint="policy:"+name,
            data_basis=f["DecisionBasisSection"](dependencies=[dep]))
        baseline = f["DecisionValidityEvaluation"](decision_lineage_key=name,status=f["DecisionValidityStatus"].ACTIVE,dependency_keys=[key])
        ref = item({"schema_version":"3.4","run_id":name,"decision_validity_envelope":envelope.model_dump(mode="json"),
            "decision_validity_baseline":baseline.model_dump(mode="json")}, "scientist.decision_packet","polisyos.scientist.DecisionPacket",
            [f["InputRef"](artifact_id=source.artifact_id,role="input.data_snapshot_ref",manifest_profile_sha256=source.manifest_profile_sha256)])
        service.register_decision_packet(packet_ref=str(ref.artifact_id),envelope=envelope,baseline=baseline,selected_packet_ref=ref)
        return ref
    a = register("lineage.a",old)
    if before: b = register("lineage.b",old)
    event = f["DecisionDependencyEvent"](event_id="world-correction.dependent-consumers",dedupe_key="world-correction.dependent-consumers",
        trigger_type=f["DecisionTriggerType"].DATA_INVALIDATION,status=f["DecisionValidityStatus"].STALE,
        reason="verified_world_model_correction_requires_revalidation",dependency_keys=["data_snapshot:"+str(old.artifact_id)],source_ref=str(new.artifact_id),
        payload={"previous_snapshot_ref":old.model_dump(mode="json"), "corrected_snapshot_ref":new.model_dump(mode="json")})
    def apply():
        service=f["DecisionValidityService"](store)
        if kind=="indexed":
            return service.record_dependency_event(event=event)
        return service.record_world_model_correction_event(event=event,predecessor_packet_ref=a,previous_snapshot_ref=old)
    n = len(apply())
    if not before: b = register("lineage.b",old)
    c=register("lineage.corrected",new)
    d=register("lineage.unrelated",other)
    def read():
        opened = f["DecisionValidityService"](cas.for_tenant("tenant-world-correction","cell-world-correction"))
        return [opened.read_current_projection(str(ref.artifact_id)).status.value for ref in [a,b,c,d]]
    first=read()
    retry=[len(apply()),len(apply())]
    return {"before":before,"kind":kind,"delivery":n,"current":first,"retry":retry,"reopened":read()}

if __name__=="__main__":
    for mode in ("exact","indexed"):
        for before in (True,False):
            with tempfile.TemporaryDirectory() as folder:
                print(json.dumps(experiment(Path(folder),before,mode)),flush=True)
