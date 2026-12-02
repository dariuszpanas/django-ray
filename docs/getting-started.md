# Getting Started

This guide creates a complete task that can be copied into a Django project. Every
name used below is either imported in the snippet or defined in the indicated file.

## Requirements

- Python 3.12, 3.13, or 3.14
- Django 6.0.8+
- Ray 2.60.1+ for the 0.9.0 baseline (released 0.8.0 uses 2.60.0+; released 0.7.x uses 2.58.0+)
- PostgreSQL for production; SQLite is sufficient for a local walkthrough

Python 3.12 is the minimum because Django 6.0 requires it. See
[Compatibility](compatibility.md) for the tested version policy.

## Install

```bash
python -m pip install django-ray
```

With PostgreSQL:

```bash
python -m pip install "django-ray[postgres]"
```

The equivalent uv command is `uv add django-ray`. Add optional extras when needed:
`django-ray[postgres]`, `django-ray[s3]`, `django-ray[gcs]`, `django-ray[object-storage]`, or
`django-ray[otel]` (installs `opentelemetry-sdk>=1.45.1` for exporting traces; core
`django-ray` pins `opentelemetry-api>=1.45.1` solely as a transitive security floor for
`ray[default]>=2.60.1` and keeps tracing disabled until `TRACING_ENABLED = True`).

!!! note "Using `uv` with `prerelease = 'disallow'`"

    Ordinary installs work out of the box. If your project enforces `prerelease = "disallow"` in
    `pyproject.toml`, `ray[default]` pulls OpenTelemetry exporter prereleases that require scoped
    `prerelease-package` entries; see [Compatibility](compatibility.md#uv-prerelease-disallow).

## Configure Django

Add the application and task backend in `settings.py`:

```python
# settings.py
INSTALLED_APPS = [
    # Your Django applications...
    "django_ray",
]

TASKS = {
    "default": {
        "BACKEND": "django_ray.backends.RayTaskBackend",
        "QUEUES": ["default"],
    },
}

DJANGO_RAY = {
    "RAY_ADDRESS": "auto",
    "RUNNER": "ray_core",
    "DEFAULT_CONCURRENCY": 10,
    "MAX_TASK_ATTEMPTS": 3,
    "RETRY_BACKOFF_SECONDS": 60,
}
```

`TASKS` tells Django where to enqueue work. `DJANGO_RAY` configures the worker that
claims it (`RAY_ADDRESS="auto"` and `RUNNER="ray_core"` are the package defaults, so local
walkthroughs and `--sync` workers start without extra boilerplate).

This walkthrough uses local Ray for development. When moving to a remote cluster:

- Ensure every remote Ray execution environment exports `DJANGO_SETTINGS_MODULE` (via the Ray
  container environment or `RUNTIME_ENV_PROFILES`) so workers can bootstrap Django and import
  your application code and dependencies.
- Set `RAY_DASHBOARD_URL` (top-level Django setting, e.g.
  `RAY_DASHBOARD_URL = "http://localhost:8265"`, or inside `DJANGO_RAY["RAY_DASHBOARD_URL"]`
  as a fallback) if you want clickable Ray Dashboard deep links in Django Admin.
- For ordinary durable background jobs on Kubernetes that need driver isolation or must survive
  task-manager restarts, start with the [Ray Job execution mode](worker-modes.md#ray-job)
  (`--ray-job` / `RUNNER="ray_job"`) and a retrievable `INPUT_STORAGE_BACKEND`. Choose
  [Cluster Ray Core](worker-modes.md#cluster-ray-core) (`--cluster=ray://ray-head.example:10001`)
  when lower per-task latency matters for bounded work whose lifetime includes the task manager's
  client connection.

Apply the database migrations:

```bash
python manage.py migrate
```

## Define a Complete Task

Create `myapp/tasks.py`:

```python
from django.tasks import task


@task(queue_name="default")
def add_numbers(left: int, right: int) -> int:
    return left + right
```

This deliberately small task verifies the queue and Ray connection without requiring
models, email configuration, or application-specific helper functions.

## Start a Worker

In a separate terminal:

```bash
python manage.py django_ray_worker --queue=default --local
```

`--local` starts Ray on the same machine and uses the low-overhead Ray Core runner.
For a logic-only check without Ray, use `--sync`. See
[Choosing an execution model](performance.md#choose-an-execution-model) before
selecting a production mode.

Linux is the supported execution target. On Windows or macOS, use an explicitly bounded Linux
environment such as WSL2 or the [Docker walkthrough](deployment/docker.md). Native Windows
compatibility is best effort through hosted GitHub Actions checks; do not run broad suites or native
Ray validation on a non-Linux workstation. See [Compatibility](compatibility.md#platforms).

## Enqueue and Read the Result

Open `python manage.py shell`:

```python
from django.tasks import TaskResultStatus, task_backends

from myapp.tasks import add_numbers

enqueued = add_numbers.enqueue(20, 22)
print(enqueued.id)
print(enqueued.status)  # READY: this object is the enqueue-time snapshot

# Run this again after the worker finishes the task.
current = task_backends["default"].get_result(enqueued.id)
print(current.status)
if current.status == TaskResultStatus.SUCCESSFUL:
    print(current.return_value)  # 42
```

`TaskResult` does not poll in the background. Call the backend's `get_result()` again
when a UI, API, or management command needs the current state.

## Before Production

> **Before production:** make these decisions explicitly.
>
> - Execution is not exactly once. Queued work can expire or be cancelled before
>   application code runs, while work that starts may repeat after lost completion
>   evidence. Make externally visible side effects idempotent. See
>   [Retry and Error Handling](retry.md#make-side-effects-idempotent).
> - A Ray-native workflow retry starts again at its entry node; successful internal
>   leaves are not durable checkpoints. Keep leaves pure or idempotent, and use separate
>   durable tasks for side-effecting stages that need independent recovery. See
>   [Workflow retries](retry.md#workflow-retries).
> - When work depends on a database transaction, enqueue it with
>   `transaction.on_commit()`. See
>   [Enqueue after a database commit](tasks.md#enqueue-after-a-database-commit).
> - `run_after` is the earliest eligibility time for one submission, not an exact start
>   time or a periodic scheduler.
> - Use PostgreSQL for production. SQLite is only supported for local walkthroughs and
>   tests.
> - Every queue selected by a producer must have a matching running task manager. See
>   [Working with Queues](queues.md#run-queue-specific-workers).
> - Queued work expires after 24 hours by default, measured from its eligibility time.
>   Choose each backend's queue-wait budget deliberately; use an unlimited queue only
>   with idempotent tasks, backlog alerts, and a drain or discard policy. See
>   [Queue expiration](tasks.md#queue-expiration).
> - Cluster Ray Core uses Ray Client. Losing its task-manager connection beyond Ray's
>   reconnect grace period terminates in-flight Ray work; an outer django-ray retry is
>   a replay, not a resume. Prefer Ray Job mode for long or coarse execution that must
>   continue independently of that connection. See
>   [Cluster Ray Core](worker-modes.md#cluster-ray-core).
> - Results larger than `MAX_RESULT_SIZE_BYTES` (1 MiB by default) write a digest-only stub under
>   the default `RESULT_STORAGE_BACKEND="digest"`; accessing `.return_value` on a digest stub raises
>   `ResultUnavailableError`. Configure `"filesystem"`, `"s3"`, or `"gcs"` if callers must retrieve
>   oversized return values. See [Result Storage](reference/result-storage.md).
>
> Review [Defining Tasks](tasks.md), [Retry and Error Handling](retry.md), and the
> workflow [durability semantics](workflows.md#durability-semantics) before moving a
> side-effecting workload into production.

## A Real Django Task

Tasks may use the ORM normally. This example uses only Django APIs and assumes the
built-in user model has an email address:

```python
# myapp/tasks.py
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.tasks import task


@task(queue_name="default")
def send_welcome_email(user_id: int) -> dict[str, str]:
    user = get_user_model().objects.get(pk=user_id)
    send_mail(
        subject="Welcome",
        message=f"Hello {user.get_username()}!",
        from_email=None,  # Uses DEFAULT_FROM_EMAIL.
        recipient_list=[user.email],
    )
    return {"sent_to": user.email}
```

Pass model primary keys rather than model instances. Task arguments and results cross
process boundaries and must be JSON-serializable.

## Verify and Monitor

The Django admin page `/admin/django_ray/raytaskexecution/` shows queue state,
attempts, errors, RuntimeEnv identity, and workflow progress. Programmatic operational
queries use the durable model:

```python
from django_ray.models import RayTaskExecution, TaskState

running = RayTaskExecution.objects.filter(state=TaskState.RUNNING)
failed = RayTaskExecution.objects.filter(state=TaskState.FAILED)
```

## Next Steps

- [Tasks](tasks.md) for arguments, results, and error behavior
- [Migrating from Celery](celery-migration.md) for workload classification,
  coexistence, and safe drain
- [Performance](performance.md) for task granularity and mode selection
- [Ray-Native Workflows](workflows.md) for chain, group, and fan-out
- [Runtime Environments](runtime-environments.md) for per-task dependencies
- [Kubernetes Deployment](deployment/kubernetes.md) for local evaluation and a production
  architecture checklist
