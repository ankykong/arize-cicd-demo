import base64
import json
import os
import subprocess
import sys
import time
from datetime import datetime

import pandas as pd
from openai import OpenAI
from arize import ArizeClient

import dotenv
dotenv.load_dotenv()

SPACE_ID = os.getenv("ARIZE_SPACE_ID")
DATASET_ID = os.getenv("ARIZE_DATASET_ID")
# AX-hosted evaluation task ("2026-12-15-105544") that runs the
# "hallucination - dataset of hallucinations" LLM-as-judge evaluator against
# experiment runs. It maps query/context_1-3 from the prompt template variables
# and scores factual=0 / hallucinated=1 (direction MINIMIZE).
EVAL_TASK_ID = os.getenv("ARIZE_EVAL_TASK_ID", "T25saW5lVGFzazo2NjY4OTpjNmQr")

POLL_INTERVAL_SECONDS = int(os.getenv("ARIZE_EVAL_POLL_INTERVAL", "10"))
POLL_TIMEOUT_SECONDS = int(os.getenv("ARIZE_EVAL_POLL_TIMEOUT", "900"))

# v8 SDK client: accepts the same API keys as the `ax` CLI. The legacy
# arize.experimental.datasets client rejects them with "auth-error: invalid token".
#
# enable_caching=False: the SDK caches downloaded datasets to local parquet, but
# this dataset carries duplicate column names (repeated annotation.* columns from
# multiple annotators), which pyarrow refuses to write ("Duplicate column names
# found"). CI runners are ephemeral, so the cache buys nothing here anyway.
arize_client = ArizeClient(
    api_key=os.getenv("ARIZE_API_KEY"),
    enable_caching=False,
)

client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))


def task(dataset_row) -> str:
    from prompts.rag_prompt import RAG_PROMPT
    print("running task")
    prompt_vars = dataset_row["attributes.llm.prompt_template.variables"]
    if isinstance(prompt_vars, str):
        prompt_vars = json.loads(prompt_vars)

    formatted_prompt = RAG_PROMPT.format(**prompt_vars)

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        temperature=0,
        messages=[
            {"role": "user", "content": formatted_prompt},
        ],
    )
    return response.choices[0].message.content


def run_task(dataset_row) -> str:
    return task(dataset_row)


def ax_json(*args: str):
    """Run an ax CLI command and parse its JSON stdout."""
    cmd = ["ax", *args, "-o", "json"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"ax command failed ({' '.join(cmd)}):\n{result.stderr}\n{result.stdout}"
        )
    return json.loads(result.stdout)


def resolve_experiment_global_id(experiment_id: str, experiment_name: str) -> str:
    """The AX task API needs the base64 global experiment ID. run_experiment may
    return a raw ID, so fall back to looking the experiment up by name."""
    try:
        if base64.b64decode(experiment_id).decode().startswith("Experiment:"):
            return experiment_id
    except Exception:
        pass

    experiments = ax_json(
        "experiments", "list", "--dataset", DATASET_ID, "--space", SPACE_ID
    ).get("experiments", [])
    for exp in experiments:
        if exp.get("name") == experiment_name:
            return exp["id"]
    raise RuntimeError(
        f"Could not find experiment named {experiment_name!r} in dataset {DATASET_ID}"
    )


def trigger_ax_eval(experiment_global_id: str) -> str:
    """Kick off the AX-hosted evaluation task against the experiment."""
    print(f"\nTriggering AX evaluation task {EVAL_TASK_ID} "
          f"for experiment {experiment_global_id}")
    run = ax_json(
        "tasks", "trigger-run", EVAL_TASK_ID,
        "--experiment-ids", experiment_global_id,
    )
    run_id = run["id"]
    print(f"AX eval task run started: {run_id} (status: {run.get('status')})")
    return run_id


def wait_for_ax_eval(run_id: str) -> dict:
    """Poll the AX task run until it reaches a terminal state."""
    deadline = time.time() + POLL_TIMEOUT_SECONDS
    while True:
        run = ax_json("tasks", "get-run", run_id)
        status = (run.get("status") or "").upper()
        print(f"AX eval run {run_id}: {status}")

        if status == "COMPLETED":
            print(
                f"AX eval run finished: {run.get('num_successes', 0)} scored, "
                f"{run.get('num_errors', 0)} errors, "
                f"{run.get('num_skipped', 0)} skipped"
            )
            if run.get("num_successes", 0) == 0:
                raise RuntimeError(
                    "AX eval run completed but scored 0 runs - check the task's "
                    "column mappings and experiment ID"
                )
            return run
        if status in ("CANCELLED", "CANCELED", "FAILED", "ERROR"):
            raise RuntimeError(f"AX eval run ended in status {status}: {run}")

        if time.time() > deadline:
            raise RuntimeError(
                f"Timed out after {POLL_TIMEOUT_SECONDS}s waiting for AX eval "
                f"run {run_id} (last status: {status})"
            )
        time.sleep(POLL_INTERVAL_SECONDS)


def get_task_evaluators() -> list[dict]:
    """Return name + direction for each evaluator attached to the AX eval task.

    Experiment exports also carry eval columns from any other task that ever
    scored this dataset, so only these evaluators' columns are used to gate CI.
    The direction matters: e.g. the hallucination evaluator scores
    factual=0 / hallucinated=1 and is MINIMIZE, so lower is better."""
    task_def = ax_json("tasks", "get", EVAL_TASK_ID)
    evaluators = []
    for ev in task_def.get("evaluators", []):
        detail = ax_json("evaluators", "get", ev["evaluator_id"])
        config = (detail.get("version") or {}).get("template_config") or {}
        evaluators.append({
            "name": ev.get("evaluator_name") or detail.get("name"),
            "direction": (config.get("direction") or "MAXIMIZE").upper(),
        })
    if not evaluators:
        raise RuntimeError(f"AX eval task {EVAL_TASK_ID} has no evaluators")
    print("Gating on AX evaluators: " + ", ".join(
        f"{e['name']} ({e['direction']})" for e in evaluators))
    return evaluators


def fetch_ax_eval_results(experiment_global_id: str) -> pd.DataFrame:
    """Export the experiment runs (now annotated with AX eval scores) as a DataFrame."""
    cmd = [
        "ax", "experiments", "export", experiment_global_id,
        "--dataset", DATASET_ID, "--space", SPACE_ID, "--stdout",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Failed to export experiment results:\n{result.stderr}")
    runs = json.loads(result.stdout)

    rows = []
    for run in runs:
        row = {"id": run.get("id"), "output": run.get("output")}
        for key, value in (run.get("additional_properties") or {}).items():
            if key.startswith("eval."):
                row[key] = value
        rows.append(row)
    return pd.DataFrame(rows)


def evaluate_experiment_results(
    experiment_df: pd.DataFrame, evaluators: list[dict], threshold: float = 0.1
):
    """
    Evaluate AX eval results DataFrame and determine success.

    Args:
        experiment_df: DataFrame of experiment runs with AX eval score columns
        evaluators: evaluators from get_task_evaluators(); only their columns count
        threshold: Maximum acceptable failure rate per evaluator (default: 0.1).
            An evaluator fails when its failure rate is GREATER than this. For
            MINIMIZE evaluators (e.g. hallucination: factual=0 / hallucinated=1)
            the failure rate is the raw mean score; MAXIMIZE scores are flipped
            (1 - score) first, so the threshold always means "fraction of runs
            judged bad".

    Returns:
        dict with keys:
            - success: bool indicating if all metrics passed threshold
            - metrics: dict of metric_name -> failure rate
            - details: human-readable summary
    """
    if experiment_df is None or experiment_df.empty:
        return {
            "success": False,
            "metrics": {},
            "details": "Failed to retrieve experiment results or no results found"
        }

    directions = {f"eval.{e['name']}.score": e["direction"] for e in evaluators}
    score_columns = [col for col in directions if col in experiment_df.columns]

    metrics = {}
    all_passed = True
    details_parts = []
    failing_explanations = []

    for col in score_columns:
        scores = pd.to_numeric(experiment_df[col], errors="coerce").dropna()
        if scores.empty:
            continue
        if directions[col] != "MINIMIZE":
            scores = 1 - scores
        failure_rate = scores.mean()
        metrics[col] = failure_rate
        passed = failure_rate <= threshold
        status = "PASS" if passed else "FAIL"
        details_parts.append(f"  {col}: {failure_rate:.2%} failing [{status}]")
        if not passed:
            all_passed = False

        # Surface the judge's explanation for every row this evaluator scored as
        # failing, so a failure is actionable instead of just a bare percentage.
        explanation_col = col[: -len(".score")] + ".explanation"
        if explanation_col in experiment_df.columns:
            failing_rows = experiment_df.loc[scores.index][scores == 1]
            for _, row in failing_rows.iterrows():
                explanation = row.get(explanation_col)
                if explanation:
                    failing_explanations.append({
                        "id": row.get("id"),
                        "output": row.get("output"),
                        "metric": col,
                        "explanation": explanation,
                    })

    if not metrics:
        return {
            "success": False,
            "metrics": {},
            "details": "No AX evaluation metrics found in experiment results"
        }

    details = f"AX Evaluation Results (fail if > {threshold:.0%} failing):\n" + "\n".join(details_parts)
    if failing_explanations:
        details += "\n\nExplanations for failing examples:\n"
        for item in failing_explanations:
            details += (
                f"\n  [{item['metric']}] run {item['id']}\n"
                f"    output: {item['output']}\n"
                f"    explanation: {item['explanation']}\n"
            )

    return {
        "success": all_passed,
        "metrics": metrics,
        "details": details,
        "failing_explanations": failing_explanations,
    }


def determine_experiment_success(
    experiment_df: pd.DataFrame,
    experiment_id: str,
    evaluators: list[dict],
    threshold: float = 0.1,
):
    """
    Evaluate AX eval results and exit with appropriate code for CI/CD.

    Exit codes:
        0 - Every metric's failure rate is at or below the threshold (success)
        1 - One or more metrics' failure rate exceeds the threshold (failure)
    """
    print(f"\n{'='*60}")
    print("EVALUATING AX EVAL RESULTS FOR CI/CD")
    print(f"Experiment ID: {experiment_id}")
    print(f"{'='*60}")

    result = evaluate_experiment_results(experiment_df, evaluators, threshold)

    print(result["details"])
    print(f"{'='*60}")

    step_summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if step_summary_path:
        with open(step_summary_path, "a") as f:
            f.write("### Hallucination Check Results\n\n")
            f.write(f"Experiment ID: `{experiment_id}`\n\n")
            f.write(f"Fails if more than {threshold:.0%} of runs are judged bad.\n\n")
            for metric, failure_rate in result["metrics"].items():
                status = "✅ PASS" if failure_rate <= threshold else "❌ FAIL"
                f.write(f"- `{metric}`: {failure_rate:.2%} failing {status}\n")
            for item in result.get("failing_explanations", []):
                f.write(
                    f"\n<details><summary>{item['metric']} — run {item['id']}</summary>\n\n"
                    f"**Output:** {item['output']}\n\n"
                    f"**Explanation:** {item['explanation']}\n\n"
                    "</details>\n"
                )

    if result["success"]:
        print("STATUS: SUCCESS - All metrics passed threshold")
        print("CI/CD: Allowing merge/push")
        sys.exit(0)
    else:
        print("STATUS: FAILURE - One or more metrics above failure threshold")
        print("CI/CD: Blocking merge/push")
        sys.exit(1)


def main():
    experiment_name = f"Github Actions RAG Benchmark {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"

    # Step 1: run the task over the dataset. Evals are NOT run locally - they run
    # server-side on AX via the evaluation task below.
    experiment, _ = arize_client.experiments.run(
        name=experiment_name,
        dataset=DATASET_ID,
        space=SPACE_ID,
        task=run_task,
    )
    if experiment is None or not experiment.id:
        raise RuntimeError("Experiment run did not return a created experiment")
    experiment_id = experiment.id
    print(f"\nExperiment created: {experiment_id} ({experiment_name})")

    # Step 2: run the hallucination eval through AX against the new experiment.
    experiment_global_id = resolve_experiment_global_id(experiment_id, experiment_name)
    evaluators = get_task_evaluators()
    run_id = trigger_ax_eval(experiment_global_id)

    # Step 3: wait (poll + sleep) for the AX eval results to come in.
    wait_for_ax_eval(run_id)

    # Step 4: pull the AX eval scores and gate the benchmark on them.
    results_df = fetch_ax_eval_results(experiment_global_id)
    determine_experiment_success(results_df, experiment_global_id, evaluators)


if __name__ == "__main__":
    main()
