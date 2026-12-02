"""Record ten real, lightweight digits classifiers over a five-minute window.

Uses measured model predictions, not generated curves. Epochs are deliberately
paced so a small CPU model produces a useful five-minute demonstration timeline.
The API key is read from LABFLOW_API_KEY or a hidden interactive prompt.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path
import platform
import threading
import time

import numpy as np
import sklearn
from sklearn.datasets import load_digits
from sklearn.linear_model import SGDClassifier
from sklearn.metrics import accuracy_score, classification_report, confusion_matrix, log_loss
from sklearn.model_selection import train_test_split
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from labflow import Client


CONFIGS = [
    (0.001, 32, 0.0001, True),
    (0.003, 32, 0.0001, True),
    (0.005, 64, 0.0001, True),
    (0.010, 64, 0.0001, True),
    (0.020, 64, 0.0001, True),
    (0.030, 128, 0.0001, True),
    (0.050, 128, 0.0001, False),
    (0.010, 32, 0.0010, True),
    (0.010, 128, 0.0100, True),
    (0.010, 64, 0.0001, False),
]


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--project-id', required=True)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--duration', type=float, default=300)
    parser.add_argument('--epochs', type=int, default=31)
    args = parser.parse_args()
    if not np.isfinite(args.duration) or args.duration <= 0 or args.epochs < 2:
        parser.error('duration must be positive and epochs must be at least 2')
    return args


def main():
    args = arguments()
    key = os.environ.get('LABFLOW_API_KEY') or getpass.getpass('Project API key (hidden): ')
    args.output.mkdir(parents=True, exist_ok=True)
    manifest = {
        'projectId': args.project_id,
        'baseUrl': args.base_url,
        'createdAt': datetime.now(timezone.utc).isoformat(),
        'durationSeconds': args.duration,
        'epochs': args.epochs,
        'runs': [],
    }
    lock = threading.Lock()

    def record(value):
        with lock:
            manifest['runs'] = [row for row in manifest['runs'] if row['index'] != value['index']]
            manifest['runs'].append(value)
            manifest['runs'].sort(key=lambda row: row['index'])
            temporary = args.output / 'manifest.tmp'
            temporary.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding='utf-8')
            temporary.replace(args.output / 'manifest.json')

    # All variants use the same held-out split; scaling never observes validation/test data.
    digits = load_digits()
    train_x, test_x, train_y, test_y = train_test_split(
        digits.data, digits.target, test_size=0.2, stratify=digits.target, random_state=42,
    )
    train_x, val_x, train_y, val_y = train_test_split(
        train_x, train_y, test_size=0.2, stratify=train_y, random_state=42,
    )
    scaler = StandardScaler().fit(train_x)
    train_x, val_x, test_x = [scaler.transform(data) for data in (train_x, val_x, test_x)]
    classes = np.arange(10)

    def train(index, config):
        lr, batch_size, alpha, average = config
        seed = 40 + index
        name = f'{index:02d} digits-sgd lr={lr:g} batch={batch_size} alpha={alpha:g}'
        directory = args.output / f'run-{index:02d}'
        directory.mkdir(exist_ok=True)
        info = {'index': index, 'name': name, 'status': 'STARTING'}
        with Client(
            api_key=key, base_url=args.base_url, capture_output=False,
            system_metrics_interval=5, heartbeat_interval=15,
            timeout=20, max_retries=2, spool_directory=args.output / 'spool',
        ) as client:
            run = None
            try:
                run = client.start_run(name, metadata={
                    'purpose': 'presentation-demo', 'data_source': 'real model training',
                    'framework': 'scikit-learn', 'model': 'SGDClassifier', 'dataset': 'digits',
                    'device': 'cpu', 'python_version': platform.python_version(),
                    'sklearn_version': sklearn.__version__, 'numpy_version': np.__version__,
                    'pacing': 'One measured training epoch every 10 seconds; no synthetic metrics',
                })
                server = client.get_run(run.id)
                if str(server['projectId']) != args.project_id:
                    raise RuntimeError('API key belongs to a different project')
                info.update(runId=str(run.id), status='RUNNING')
                record(info)
                print(f'START {index:02d} run={run.id} {name}', flush=True)
                parameters = {
                    'model': 'SGDClassifier', 'dataset': 'sklearn.digits', 'loss': 'log_loss',
                    'epochs': args.epochs, 'batch_size': batch_size, 'learning_rate': lr,
                    'alpha': alpha, 'average': average, 'seed': seed, 'split_seed': 42,
                    'preprocessing': 'StandardScaler(train_only)', 'device': 'cpu',
                    'train_samples': len(train_y), 'validation_samples': len(val_y),
                    'test_samples': len(test_y), 'features': train_x.shape[1],
                    'target_duration_seconds': args.duration,
                    'epoch_interval_seconds': args.duration / (args.epochs - 1),
                    'system_metrics_interval_seconds': 5,
                }
                run.params(parameters)
                run.log(f'Real training started: {len(train_y)} train / {len(val_y)} validation / '
                        f'{len(test_y)} test samples. Epoch pacing is deliberate for a five-minute demo.')
                model = SGDClassifier(
                    loss='log_loss', penalty='l2', alpha=alpha, learning_rate='constant',
                    eta0=lr, shuffle=False, random_state=seed, average=average, n_jobs=1,
                )
                rng = np.random.default_rng(seed)
                start = time.monotonic()
                step = 0
                history = []
                for epoch in range(1, args.epochs + 1):
                    deadline = start + (epoch - 1) * args.duration / (args.epochs - 1)
                    time.sleep(max(0, deadline - time.monotonic()))
                    epoch_start = time.monotonic()
                    order = rng.permutation(len(train_y))
                    for offset in range(0, len(order), batch_size):
                        batch = order[offset:offset + batch_size]
                        model.partial_fit(train_x[batch], train_y[batch], classes=classes)
                        step += 1
                    train_probs, val_probs = model.predict_proba(train_x), model.predict_proba(val_x)
                    metrics = {
                        'train_loss': float(log_loss(train_y, train_probs, labels=classes)),
                        'train_accuracy': float(accuracy_score(train_y, classes[train_probs.argmax(axis=1)])),
                        'val_loss': float(log_loss(val_y, val_probs, labels=classes)),
                        'val_accuracy': float(accuracy_score(val_y, classes[val_probs.argmax(axis=1)])),
                        'epoch_duration_seconds': time.monotonic() - epoch_start,
                    }
                    run.metric(metrics, epoch=epoch, step=step)
                    row = {'epoch': epoch, 'step': step, 'elapsed': time.monotonic() - start, **metrics}
                    history.append(row)
                    progress = (f'epoch={epoch:02d}/{args.epochs} step={step} '
                                f'train_loss={metrics["train_loss"]:.4f} val_loss={metrics["val_loss"]:.4f} '
                                f'train_accuracy={metrics["train_accuracy"]:.4f} '
                                f'val_accuracy={metrics["val_accuracy"]:.4f}')
                    run.log(progress, source='STDOUT')
                    if epoch == 1 or epoch % 5 == 0 or epoch == args.epochs:
                        print(f'PROGRESS {index:02d} {progress}', flush=True)

                # The held-out test set is evaluated only after all training has finished.
                probabilities = model.predict_proba(test_x)
                predictions = classes[probabilities.argmax(axis=1)]
                test_metrics = {
                    'test_loss': float(log_loss(test_y, probabilities, labels=classes)),
                    'test_accuracy': float(accuracy_score(test_y, predictions)),
                }
                run.metric(test_metrics, epoch=args.epochs, step=step)
                report = classification_report(test_y, predictions, labels=classes, digits=4, zero_division=0)
                run.text('classification_report', report, step=step)
                run.text('confusion_matrix', json.dumps(confusion_matrix(test_y, predictions).tolist()), step=step)
                samples = '\n'.join(
                    f'sample={n} actual={test_y[n]} predicted={predictions[n]} '
                    f'confidence={probabilities[n].max():.4f}' for n in range(20)
                )
                run.text('prediction_samples', samples, step=step)
                (directory / 'classification_report.txt').write_text(report, encoding='utf-8')
                (directory / 'training_history.json').write_text(
                    json.dumps({'parameters': parameters, 'epochs': history, **test_metrics}, indent=2), encoding='utf-8',
                )
                np.savetxt(directory / 'predictions.csv',
                           np.column_stack((test_y, predictions, probabilities.max(axis=1))),
                           delimiter=',', header='actual,predicted,confidence', comments='', fmt=['%d', '%d', '%.8f'])
                np.savez_compressed(directory / 'model.npz', coef=model.coef_, intercept=model.intercept_,
                                    classes=model.classes_, scaler_mean=scaler.mean_, scaler_scale=scaler.scale_)
                artifact_ids = []
                for filename, kind in [('classification_report.txt', 'REPORT'), ('training_history.json', 'REPORT'),
                                       ('predictions.csv', 'PREDICTION'), ('model.npz', 'MODEL')]:
                    source = directory / filename
                    artifact_id = run.upload_artifact(source, kind=kind)
                    downloaded = run.download_artifact(artifact_id, directory / ('verified-' + filename))
                    if hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(downloaded.read_bytes()).digest():
                        raise RuntimeError('Artifact round-trip verification failed')
                    artifact_ids.append(str(artifact_id))
                run.log(f'Finished real training; test_accuracy={test_metrics["test_accuracy"]:.4f}; '
                        'four result files uploaded and downloaded with matching SHA-256 checksums.')
                run.finish()
                server = client.get_run(run.id)
                if server['status'] != 'COMPLETED':
                    raise RuntimeError('Server did not confirm completion')
                duration = (datetime.fromisoformat(server['endedAt'].replace('Z', '+00:00')) -
                            datetime.fromisoformat(server['startedAt'].replace('Z', '+00:00'))).total_seconds()
                info.update(status='COMPLETED', durationSeconds=duration,
                            startedAt=server['startedAt'], endedAt=server['endedAt'],
                            artifacts=artifact_ids, telemetry=run.telemetry_status, **test_metrics)
                record(info)
                print(f'DONE {index:02d} run={run.id} duration={duration:.1f}s '
                      f'test_accuracy={test_metrics["test_accuracy"]:.4f}', flush=True)
                return info
            except Exception as error:
                if run is not None and run.state == 'RUNNING':
                    try:
                        run.fail(f'Demo training interrupted: {type(error).__name__}: {str(error).replace(key, "[REDACTED]")}')
                    except Exception:
                        pass
                info.update(status='ERROR', error=str(error).replace(key, '[REDACTED]'))
                record(info)
                raise

    failures = []
    # Ten independently tracked models share a tiny dataset; native BLAS threads stay bounded.
    with threadpool_limits(limits=1), ThreadPoolExecutor(max_workers=10) as executor:
        futures = {executor.submit(train, n, config): n for n, config in enumerate(CONFIGS, 1)}
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as error:
                failures.append(futures[future])
                print(f'ERROR {futures[future]:02d} {type(error).__name__}: '
                      f'{str(error).replace(key, "[REDACTED]")}', flush=True)
    print(f'RESULT completed={10 - len(failures)} failed={len(failures)} manifest={args.output / "manifest.json"}', flush=True)
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
