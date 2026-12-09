from datetime import datetime, timezone


def utc(value: datetime | None):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def dataset_view(dataset, include_rows=False):
    item = {
        "id": dataset.id, "name": dataset.name, "count": len(dataset.rows),
        "checksum": dataset.checksum, "author": dataset.author, "created_at": utc(dataset.created_at),
    }
    if include_rows:
        item["rows"] = dataset.rows
    return item


def run_view(run, include_result=False):
    item = {
        "id": run.id, "dataset_id": run.dataset_id, "label": run.label, "parameter": run.parameter,
        "status": run.status, "error": run.error, "actor": run.actor,
        "created_at": utc(run.created_at), "started_at": utc(run.started_at),
        "finished_at": utc(run.finished_at),
    }
    if include_result:
        item["result"] = run.result
    return item


def review_view(review):
    return {
        "id": review.id, "run_id": review.run_id, "decision": review.decision,
        "samples": review.samples, "note": review.note, "reviewer": review.reviewer,
        "created_at": utc(review.created_at),
    }


def corridor_view(report, created=None):
    item = {
        "id": report.id,
        "batch_key": report.batch_key,
        "dataset_id": report.dataset_id,
        "run_id": report.run_id,
        "name": report.name,
        "source": report.source,
        "actor": report.actor,
        "method": report.method,
        "method_version": report.method_version,
        "corridor_average_cm": report.average_cm,
        "average_cm": report.average_cm,
        "reinforcement_line_cm": report.reinforcement_line_cm,
        "reinforcement_required": report.reinforcement_required,
        "naive_mean_cm": report.naive_mean_cm,
        "grid_mean_cm": report.grid_mean_cm,
        "cross_check_delta_cm": report.cross_check_delta_cm,
        "point_count": report.point_count,
        "area_m2": report.area_m2,
        "bounds": report.bounds_json or {},
        "stats": report.stats_json or {},
        "artifact": report.artifact,
        "created_at": utc(report.created_at),
        "updated_at": utc(report.updated_at),
    }
    if created is not None:
        item["created"] = created
    return item


def audit_view(event):
    return {"actor": event.actor, "action": event.action, "subject": event.subject, "created_at": utc(event.created_at)}
