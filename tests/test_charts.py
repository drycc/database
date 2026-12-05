"""Assertions against resources rendered by the real Helm chart."""

import json
import re
import unittest

from tests.chart_helpers import prepared_chart, render_chart


def _scalar(value):
    if value == "{}":
        return {}
    if value == "[]":
        return []
    if value.startswith('"'):
        return json.loads(value)
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    if value in ("null", "~"):
        return None
    if value == "true":
        return True
    if value == "false":
        return False
    if re.fullmatch(r"-?[0-9]+", value):
        return int(value)
    return value


def _tokens(source):
    """Tokenize the YAML subset emitted in these Kubernetes manifests."""
    lines = source.splitlines()
    result = []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            continue
        indent = len(line) - len(line.lstrip(" "))
        content = line[indent:].rstrip()
        if content.endswith(": |") or content == "- |":
            block = []
            while index < len(lines):
                block_line = lines[index]
                if block_line.strip() and len(block_line) - len(block_line.lstrip(" ")) <= indent:
                    break
                block.append(block_line)
                index += 1
            non_empty = [len(item) - len(item.lstrip(" ")) for item in block if item.strip()]
            block_indent = min(non_empty) if non_empty else indent + 2
            text = "\n".join(item[block_indent:] for item in block) + "\n"
            content = content[:-1] + json.dumps(text)
        result.append([indent, content])
    return result


def _split_mapping(content):
    match = re.match(r"(.+?):(?:\s+(.*))?$", content)
    if match is None:
        return None
    return _scalar(match.group(1).strip()), (match.group(2) or "").strip()


def _parse_block(tokens, index, indent):
    if tokens[index][0] == indent and (
        tokens[index][1] == "-" or tokens[index][1].startswith("- ")
    ):
        return _parse_list(tokens, index, indent)
    return _parse_map(tokens, index, indent)


def _parse_map(tokens, index, indent):
    result = {}
    while index < len(tokens) and tokens[index][0] == indent:
        content = tokens[index][1]
        if content == "-" or content.startswith("- "):
            break
        key, value = _split_mapping(content)
        index += 1
        if value:
            result[key] = _scalar(value)
        elif index < len(tokens) and (
            tokens[index][0] > indent
            or (
                tokens[index][0] == indent
                and (tokens[index][1] == "-" or tokens[index][1].startswith("- "))
            )
        ):
            child_indent = tokens[index][0]
            result[key], index = _parse_block(tokens, index, child_indent)
        else:
            result[key] = None
    return result, index


def _parse_list(tokens, index, indent):
    result = []
    while index < len(tokens) and tokens[index][0] == indent:
        content = tokens[index][1]
        if content != "-" and not content.startswith("- "):
            break
        value = content[1:].strip()
        if not value:
            index += 1
            if index < len(tokens) and tokens[index][0] > indent:
                child_indent = tokens[index][0]
                item, index = _parse_block(tokens, index, child_indent)
            else:
                item = None
        elif _split_mapping(value) is not None:
            tokens[index] = [indent + 2, value]
            item, index = _parse_map(tokens, index, indent + 2)
        else:
            item = _scalar(value)
            index += 1
        result.append(item)
    return result, index


def _resources(rendered, kind):
    resources = []
    for document in re.split(r"(?m)^---\s*$", rendered):
        if not re.search(rf"(?m)^kind: {re.escape(kind)}\s*$", document):
            continue
        tokens = _tokens(document)
        resource, index = _parse_block(tokens, 0, tokens[0][0])
        if index != len(tokens):
            raise AssertionError(f"could not parse the complete {kind} manifest")
        resources.append(resource)
    return resources


def _resource(rendered, kind, name=None):
    resources = _resources(rendered, kind)
    if name is not None:
        resources = [
            resource
            for resource in resources
            if resource["metadata"].get("name") == name
        ]
    if len(resources) != 1:
        description = kind if name is None else f"{kind} named {name}"
        raise AssertionError(
            f"expected exactly one {description}, found {len(resources)}"
        )
    return resources[0]


def _env_values(entries):
    return {item["name"]: item.get("value") for item in entries}


def _database_env_entries(rendered):
    stateful_set = _resource(rendered, "StatefulSet")
    containers = stateful_set["spec"]["template"]["spec"]["containers"]
    database = next(item for item in containers if item["name"] == "drycc-database")
    return database["env"]


def _database_env(rendered):
    return _env_values(_database_env_entries(rendered))


_BACKUP_ENV_PROBE = """
apiVersion: v1
kind: Pod
metadata:
  name: backup-env-probe
spec:
  containers:
  - name: backup
    image: registry.invalid/backup-probe:latest
{{ include "database.backupEnvs" . | nindent 4 }}
"""


class ChartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.chart_context = prepared_chart()
        cls.chart_context.__enter__()
        try:
            cls.default_rendered = render_chart({})
            cls.bypass_rendered = render_chart({"patroni.bypassApiService": "true"})
            cls.network_policy = _resource(cls.default_rendered, "NetworkPolicy")
            cls.stateful_set = _resource(cls.default_rendered, "StatefulSet")
        except Exception:
            cls.chart_context.__exit__(None, None, None)
            raise

    @classmethod
    def tearDownClass(cls):
        cls.chart_context.__exit__(None, None, None)

    def assert_walg_render_fails(self, values, message):
        with self.assertRaises(RuntimeError) as caught:
            render_chart(values)
        self.assertIn(message, str(caught.exception))

    def backup_env_entries(self, values=None):
        try:
            rendered = render_chart(
                values or {}, extra_templates={"backup-env-probe.yaml": _BACKUP_ENV_PROBE}
            )
        except RuntimeError as error:
            self.fail(f"database.backupEnvs did not render: {error}")
        pod = _resource(rendered, "Pod", name="backup-env-probe")
        return pod["spec"]["containers"][0]["env"]

    def test_default_walg_prefix_is_cluster_and_major_specific(self):
        env = _database_env(self.default_rendered)
        expected = {
            "WALG_ENABLED": "true",
            "WALG_S3_PREFIX": "s3://database/drycc/drycc-database/pg18",
            "WALG_PREVENT_WAL_OVERWRITE": "true",
            "RETAIN_FULL_BACKUPS": "30",
            "WALG_WAL_PUSH_TIMEOUT": "60s",
            "WALG_WAL_FETCH_TIMEOUT": "60s",
            "WALG_REPLICATION_CIDR": "",
            "AWS_ACCESS_KEY_ID": "$(DRYCC_STORAGE_ACCESSKEY)",
            "AWS_SECRET_ACCESS_KEY": "$(DRYCC_STORAGE_SECRETKEY)",
            "AWS_ENDPOINT": "$(DRYCC_STORAGE_ENDPOINT)",
            "AWS_S3_FORCE_PATH_STYLE": "$(DRYCC_STORAGE_PATH_STYLE)",
        }
        for name, value in expected.items():
            with self.subTest(name=name):
                self.assertEqual(env.get(name), value)
        for name in (
            "WALG_RESTORE_S3_PREFIX",
            "WALG_RESTORE_BACKUP_NAME",
            "WALG_RESTORE_TARGET_TIME",
        ):
            self.assertNotIn(name, env)

    def test_walg_prefix_uses_the_declared_postgres_major_version(self):
        rendered = render_chart({"postgres.majorVersion": "19"})

        self.assertEqual(
            _database_env(rendered).get("WALG_S3_PREFIX"),
            "s3://database/drycc/drycc-database/pg19",
        )

    def test_major_upgrade_is_opt_in(self):
        self.assertEqual(_resources(self.default_rendered, "Job"), [])
        self.assertEqual(self.stateful_set["spec"]["replicas"], 3)

    def test_major_upgrade_stops_database_pods_and_renders_one_job(self):
        rendered = render_chart(
            {
                "postgres.majorVersion": "19",
                "upgrade.enabled": "true",
                "persistence.enabled": "true",
                "upgrade.sourceMinor": "6",
                "upgrade.primaryPVC": "database-data-drycc-database-0",
            }
        )

        stateful_set = _resource(rendered, "StatefulSet")
        self.assertEqual(stateful_set["spec"]["replicas"], 0)

        jobs = _resources(rendered, "Job")
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertTrue(
            job["metadata"]["name"].startswith("drycc-database-pg-upgrade-")
        )
        self.assertEqual(job["spec"]["backoffLimit"], 0)

        pod_spec = job["spec"]["template"]["spec"]
        self.assertEqual(pod_spec["restartPolicy"], "Never")
        data_volume = next(
            volume for volume in pod_spec["volumes"] if volume["name"] == "data"
        )
        self.assertEqual(
            data_volume["persistentVolumeClaim"]["claimName"],
            "database-data-drycc-database-0",
        )

        prepare = pod_spec["initContainers"][0]
        self.assertEqual(prepare["name"], "prepare-old")
        self.assertIn("/usr/share/scripts/pg-upgrade/prepare.sh", prepare["command"])

        upgrade = pod_spec["containers"][0]
        self.assertEqual(upgrade["name"], "upgrade")
        self.assertIn("/usr/share/scripts/pg-upgrade/run.sh", upgrade["command"])

    def test_major_upgrade_requires_persistence(self):
        with self.assertRaises(RuntimeError) as caught:
            render_chart(
                {
                    "upgrade.enabled": "true",
                    "persistence.enabled": "false",
                }
            )

        self.assertIn("persistence.enabled", str(caught.exception))

    def test_major_upgrade_requires_a_source_minor(self):
        with self.assertRaises(RuntimeError) as caught:
            render_chart(
                {
                    "upgrade.enabled": "true",
                    "persistence.enabled": "true",
                    "upgrade.primaryPVC": "database-data-drycc-database-0",
                }
            )

        self.assertIn("upgrade.sourceMinor", str(caught.exception))

    def test_major_upgrade_requires_a_primary_pvc(self):
        with self.assertRaises(RuntimeError) as caught:
            render_chart(
                {
                    "upgrade.enabled": "true",
                    "persistence.enabled": "true",
                    "upgrade.sourceMinor": "6",
                    "upgrade.primaryPVC": "",
                }
            )

        self.assertIn("upgrade.primaryPVC", str(caught.exception))

    def test_storage_region_is_opt_in_for_database_and_backup(self):
        for label, values in (
            ("default", {}),
            ("explicitly empty", {"storageRegion": ""}),
        ):
            with self.subTest(label=label):
                rendered = render_chart(values)
                self.assertNotIn("AWS_REGION", _database_env(rendered))
                self.assertNotIn(
                    "AWS_REGION", _env_values(self.backup_env_entries(values))
                )

        custom_values = {"storageRegion": "eu-central-1"}
        custom = render_chart(custom_values)
        self.assertEqual(_database_env(custom).get("AWS_REGION"), "eu-central-1")
        self.assertEqual(
            _env_values(self.backup_env_entries(custom_values)).get("AWS_REGION"),
            "eu-central-1",
        )

    def test_walg_prefix_honors_explicit_and_external_storage_buckets(self):
        external = render_chart(
            {
                "storageEndpoint": "https://s3.example.test",
                "storageBucket": "external-backups",
            }
        )
        self.assertEqual(
            _database_env(external).get("WALG_S3_PREFIX"),
            "s3://external-backups/drycc/drycc-database/pg18",
        )

        internal = render_chart({"storageBucket": "ignored-internally"})
        self.assertEqual(
            _database_env(internal).get("WALG_S3_PREFIX"),
            "s3://database/drycc/drycc-database/pg18",
        )

        explicit = render_chart({"walG.prefix": "s3://custom/restore-target"})
        self.assertEqual(
            _database_env(explicit).get("WALG_S3_PREFIX"),
            "s3://custom/restore-target",
        )

    def test_backup_replication_cidr_is_explicit(self):
        self.assertEqual(
            _database_env(self.default_rendered).get("WALG_REPLICATION_CIDR"), ""
        )
        rendered = render_chart({"walG.replicationCidr": "10.244.0.0/16"})
        self.assertEqual(
            _database_env(rendered).get("WALG_REPLICATION_CIDR"), "10.244.0.0/16"
        )

    def test_open_replication_cidr_requires_deliberate_override(self):
        # WARNING: /0 allows replication connections from every IPv4 address.
        # It is accepted only as an explicit administrator override, never a default.
        rendered = render_chart({"walG.replicationCidr": "0.0.0.0/0"})
        self.assertEqual(
            _database_env(rendered).get("WALG_REPLICATION_CIDR"), "0.0.0.0/0"
        )

    def test_backup_env_excludes_application_and_superuser_passwords(self):
        entries = self.backup_env_entries()
        env = _env_values(entries)
        for name in (
            "DRYCC_DATABASE_USER",
            "DRYCC_DATABASE_PASSWORD",
            "DRYCC_DATABASE_SUPERUSER",
            "DRYCC_DATABASE_SUPERUSER_PASSWORD",
            "RETAIN_BACKUPS_AGE",
        ):
            self.assertNotIn(name, env)
        self.assertFalse(any(name.startswith("PATRONI_") for name in env))
        self.assertEqual(env.get("PGHOST"), "drycc-database")
        self.assertEqual(env.get("PGPORT"), "5432")
        self.assertEqual(env.get("PGDATABASE"), "postgres")
        self.assertEqual(env.get("RETAIN_FULL_BACKUPS"), "30")
        self.assertEqual(env.get("DRYCC_STORAGE_BUCKET"), "database")
        self.assertEqual(env.get("AWS_ACCESS_KEY_ID"), "$(DRYCC_STORAGE_ACCESSKEY)")
        replicator = next(
            item for item in entries if item["name"] == "DRYCC_DATABASE_REPLICATOR"
        )
        self.assertEqual(
            replicator.get("valueFrom"),
            {
                "secretKeyRef": {
                    "name": "database-creds",
                    "key": "replicator",
                }
            },
        )
        self.assertIn("DRYCC_DATABASE_REPLICATOR_PASSWORD", env)

    def test_backup_cronjob_has_walg_lifecycle_controls(self):
        cronjob = _resource(self.default_rendered, "CronJob")
        spec = cronjob["spec"]
        self.assertEqual(spec.get("timeZone"), "Etc/UTC")
        self.assertEqual(spec.get("concurrencyPolicy"), "Forbid")
        self.assertEqual(spec.get("startingDeadlineSeconds"), 600)
        self.assertEqual(spec.get("suspend"), False)

        job_spec = spec["jobTemplate"]["spec"]
        self.assertEqual(job_spec.get("activeDeadlineSeconds"), 21600)
        self.assertEqual(job_spec.get("backoffLimit"), 1)
        pod_spec = job_spec["template"]["spec"]
        self.assertEqual(pod_spec.get("restartPolicy"), "Never")
        self.assertEqual(pod_spec.get("automountServiceAccountToken"), False)
        self.assertEqual(
            pod_spec["containers"][0]["env"], self.backup_env_entries()
        )

        customized = _resource(
            render_chart(
                {
                    "cronjob.startingDeadlineSeconds": "123",
                    "cronjob.activeDeadlineSeconds": "456",
                    "cronjob.backoffLimit": "2",
                }
            ),
            "CronJob",
        )
        customized_spec = customized["spec"]
        self.assertEqual(customized_spec.get("startingDeadlineSeconds"), 123)
        customized_job = customized_spec["jobTemplate"]["spec"]
        self.assertEqual(customized_job.get("activeDeadlineSeconds"), 456)
        self.assertEqual(customized_job.get("backoffLimit"), 2)

    def test_backup_cronjob_is_suspended_during_major_upgrade(self):
        rendered = render_chart(
            {
                "upgrade.enabled": "true",
                "persistence.enabled": "true",
                "upgrade.sourceMinor": "6",
                "upgrade.primaryPVC": "database-data-drycc-database-0",
            }
        )

        self.assertEqual(
            _resource(rendered, "CronJob")["spec"].get("suspend"), True
        )

    def test_backup_cronjob_is_suspended_during_restore(self):
        rendered = render_chart(
            {
                "walG.restore.enabled": "true",
                "walG.restore.sourcePrefix": (
                    "s3://database/source/drycc-database/pg18"
                ),
            }
        )
        self.assertEqual(
            _resource(rendered, "CronJob")["spec"].get("suspend"), True
        )

    def test_walg_disabled_removes_backup_cronjob(self):
        self.assertEqual(
            _resources(render_chart({"walG.enabled": "false"}), "CronJob"), []
        )
        self.assertEqual(
            _resources(render_chart({"cronjob.enabled": "false"}), "CronJob"), []
        )

    def test_legacy_retention_environment_is_not_rendered(self):
        rendered = render_chart({"cronjob.retainBackupsAge": "1d"})
        self.assertNotIn("RETAIN_BACKUPS_AGE", _database_env(rendered))
        cronjob = _resource(rendered, "CronJob")
        pod_spec = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        env = _env_values(pod_spec["containers"][0]["env"])
        self.assertNotIn("RETAIN_BACKUPS_AGE", env)

    def test_restore_requires_source_and_distinct_target_prefix(self):
        source = "s3://database/source/drycc-database/pg18"
        invalid_cases = (
            (
                "restore without WAL-G",
                {
                    "walG.enabled": "false",
                    "walG.restore.enabled": "true",
                    "walG.restore.sourcePrefix": source,
                },
                "walG.restore requires walG.enabled=true",
            ),
            (
                "empty source",
                {"walG.restore.enabled": "true"},
                "walG.restore.sourcePrefix must not be empty",
            ),
            (
                "whitespace source",
                {
                    "walG.restore.enabled": "true",
                    "walG.restore.sourcePrefix": "   ",
                },
                "walG.restore.sourcePrefix must not be empty",
            ),
            (
                "default target reused as source",
                {
                    "walG.restore.enabled": "true",
                    "walG.restore.sourcePrefix": (
                        "s3://database/drycc/drycc-database/pg18"
                    ),
                },
                "walG.restore.sourcePrefix must differ from the current WAL-G prefix",
            ),
            (
                "explicit target reused as source",
                {
                    "walG.prefix": "s3://custom/target",
                    "walG.restore.enabled": "true",
                    "walG.restore.sourcePrefix": "s3://custom/target",
                },
                "walG.restore.sourcePrefix must differ from the current WAL-G prefix",
            ),
            (
                "source has a trailing slash",
                {
                    "walG.restore.enabled": "true",
                    "walG.restore.sourcePrefix": (
                        "s3://database/drycc/drycc-database/pg18/"
                    ),
                },
                "walG.restore.sourcePrefix must be canonical",
            ),
            (
                "target has a trailing slash",
                {
                    "walG.prefix": "s3://custom/target/",
                    "walG.restore.enabled": "true",
                    "walG.restore.sourcePrefix": "s3://custom/target",
                },
                "walG.prefix must be canonical",
            ),
            (
                "source has surrounding whitespace",
                {
                    "walG.restore.enabled": "true",
                    "walG.restore.sourcePrefix": " " + source + " ",
                },
                "walG.restore.sourcePrefix must be canonical",
            ),
            (
                "target has surrounding whitespace",
                {
                    "walG.prefix": " s3://custom/target ",
                    "walG.restore.enabled": "true",
                    "walG.restore.sourcePrefix": source,
                },
                "walG.prefix must be canonical",
            ),
        )
        for label, values, message in invalid_cases:
            with self.subTest(label=label):
                self.assert_walg_render_fails(values, message)

        rendered = render_chart(
            {
                "walG.restore.enabled": "true",
                "walG.restore.sourcePrefix": source,
            }
        )
        env = _database_env(rendered)
        self.assertEqual(
            env.get("WALG_S3_PREFIX"),
            "s3://database/drycc/drycc-database/pg18",
        )
        self.assertEqual(env.get("WALG_RESTORE_S3_PREFIX"), source)
        self.assertEqual(env.get("WALG_RESTORE_BACKUP_NAME"), "LATEST")
        self.assertEqual(env.get("WALG_RESTORE_TARGET_TIME"), "")

    def test_pitr_requires_specific_backup_and_target_time_timezone(self):
        source = "s3://database/source/drycc-database/pg18"
        common = {
            "walG.restore.enabled": "true",
            "walG.restore.sourcePrefix": source,
            "walG.restore.targetTime": "2026-12-04T12:00:00",
        }
        for backup_name in ("LATEST", ""):
            with self.subTest(backup_name=backup_name or "empty"):
                self.assert_walg_render_fails(
                    {**common, "walG.restore.backupName": backup_name},
                    "walG.restore.backupName must name a specific backup when targetTime is set",
                )
        self.assert_walg_render_fails(
            {**common, "walG.restore.backupName": "base_00000001"},
            "walG.restore.targetTime must end with Z or a numeric timezone offset",
        )

        for target_time in (
            "2026-12-04T12:00:00Z",
            "2026-12-04T12:00:00+08:00",
            "2026-12-04T12:00:00-0500",
        ):
            with self.subTest(target_time=target_time):
                rendered = render_chart(
                    {
                        **common,
                        "walG.restore.backupName": "base_00000001",
                        "walG.restore.targetTime": target_time,
                    }
                )
                env = _database_env(rendered)
                self.assertEqual(env.get("WALG_RESTORE_BACKUP_NAME"), "base_00000001")
                self.assertEqual(env.get("WALG_RESTORE_TARGET_TIME"), target_time)

    def test_walg_disabled_omits_walg_environment(self):
        enabled_env = _database_env(self.default_rendered)
        self.assertEqual(enabled_env.get("WALG_ENABLED"), "true")

        rendered = render_chart({"walG.enabled": "false"})
        env = _database_env(rendered)
        omitted = [
            name
            for name in env
            if name.startswith("WALG_")
            or name.startswith("AWS_")
            or name == "RETAIN_FULL_BACKUPS"
        ]
        self.assertEqual(omitted, [])
        self.assertEqual(env.get("DRYCC_STORAGE_BUCKET"), "database")

    def test_retention_must_be_a_positive_integer(self):
        for value in ("", "0", "-1", "1.5", "thirty", " 30"):
            with self.subTest(value=value):
                self.assert_walg_render_fails(
                    {"walG.retainFullBackups": value},
                    "walG.retainFullBackups must be a positive integer",
                )
        rendered = render_chart({"walG.retainFullBackups": "7"})
        self.assertEqual(_database_env(rendered).get("RETAIN_FULL_BACKUPS"), "7")

    def test_timeouts_must_be_positive_durations(self):
        for name in ("walG.walPushTimeout", "walG.walFetchTimeout"):
            for value in ("", "0", "0.0s", "-1s", "soon", "1 s", "1d", "60"):
                with self.subTest(name=name, value=value):
                    self.assert_walg_render_fails(
                        {name: value}, f"{name} must be a positive duration"
                    )
        rendered = render_chart(
            {"walG.walPushTimeout": "0.5s", "walG.walFetchTimeout": "1.25m"}
        )
        env = _database_env(rendered)
        self.assertEqual(env.get("WALG_WAL_PUSH_TIMEOUT"), "0.5s")
        self.assertEqual(env.get("WALG_WAL_FETCH_TIMEOUT"), "1.25m")

    def test_replication_cidr_rejects_whitespace_and_malformed_networks(self):
        for value in (
            "10.244.0.0 /16",
            "10.244.0.0/16 ",
            "not-a-cidr",
            "10.244.0.0/33",
            "999.1.1.1/8",
            "2001:db8::/129",
            "2001:::db8::/64",
        ):
            with self.subTest(value=value):
                self.assert_walg_render_fails(
                    {"walG.replicationCidr": value},
                    "walG.replicationCidr must be a valid CIDR without whitespace",
                )
        for value in ("2001:db8::/32", "::/0"):
            with self.subTest(valid=value):
                rendered = render_chart({"walG.replicationCidr": value})
                self.assertEqual(
                    _database_env(rendered).get("WALG_REPLICATION_CIDR"), value
                )

    def test_patroni_api_is_limited_to_database_pods(self):
        ingress = self.network_policy["spec"]["ingress"]
        self.assertEqual(len(ingress), 2)
        patroni_rules = [
            rule
            for rule in ingress
            if any(port.get("port") == 8008 for port in rule.get("ports", []))
        ]
        self.assertEqual(len(patroni_rules), 1)
        self.assertEqual(
            patroni_rules[0],
            {
                "from": [
                    {"podSelector": {"matchLabels": {"app": "drycc-database"}}}
                ],
                "ports": [{"protocol": "TCP", "port": 8008}],
            },
        )

    def test_database_and_metrics_ports_keep_same_namespace_access(self):
        ingress = self.network_policy["spec"]["ingress"]
        same_namespace_rules = [
            rule for rule in ingress if rule.get("from") == [{"podSelector": {}}]
        ]
        self.assertEqual(len(same_namespace_rules), 1)
        self.assertEqual(
            same_namespace_rules[0].get("ports"),
            [
                {"protocol": "TCP", "port": 5432},
                {"protocol": "TCP", "port": 9187},
            ],
        )

    def test_patroni_liveness_uses_localhost_exec(self):
        containers = self.stateful_set["spec"]["template"]["spec"]["containers"]
        database = next(item for item in containers if item["name"] == "drycc-database")
        liveness = database["livenessProbe"]
        self.assertNotIn("httpGet", liveness)
        self.assertEqual(
            liveness.get("exec"),
            {"command": ["curl", "--fail", "http://localhost:8008/liveness"]},
        )
        self.assertEqual(
            {key: liveness.get(key) for key in (
                "failureThreshold",
                "initialDelaySeconds",
                "periodSeconds",
                "successThreshold",
                "timeoutSeconds",
            )},
            {
                "failureThreshold": 3,
                "initialDelaySeconds": 10,
                "periodSeconds": 10,
                "successThreshold": 1,
                "timeoutSeconds": 5,
            },
        )
        self.assertEqual(
            database["readinessProbe"].get("exec"),
            {"command": ["init-stack", "pg_isready", "-q"]},
        )

    def test_default_role_has_only_least_privilege_endpoint_and_pod_rules(self):
        role = _resource(self.default_rendered, "Role")
        self.assertEqual(
            role["rules"],
            [
                {
                    "apiGroups": [""],
                    "resources": ["endpoints"],
                    "verbs": ["create", "get", "list", "patch", "update", "watch"],
                },
                {
                    "apiGroups": [""],
                    "resources": ["pods"],
                    "verbs": ["get", "list", "patch", "update", "watch"],
                },
            ],
        )

    def test_config_service_is_headless_and_has_patroni_labels(self):
        service = _resource(
            self.default_rendered, "Service", name="drycc-database-config"
        )
        self.assertEqual(service["spec"]["clusterIP"], "None")
        self.assertEqual(
            service["metadata"]["labels"],
            {"app": "drycc-database", "cluster-name": "drycc-database"},
        )

    def test_cluster_authorization_is_not_rendered_by_default(self):
        self.assertEqual(_resources(self.default_rendered, "ClusterRole"), [])
        self.assertEqual(_resources(self.default_rendered, "ClusterRoleBinding"), [])

    def test_bypass_renders_only_kubernetes_endpoint_cluster_authorization(self):
        cluster_roles = _resources(self.bypass_rendered, "ClusterRole")
        cluster_role_bindings = _resources(self.bypass_rendered, "ClusterRoleBinding")
        self.assertEqual(len(cluster_roles), 1)
        self.assertEqual(len(cluster_role_bindings), 1)
        self.assertEqual(
            cluster_role_bindings[0]["metadata"]["name"], "drycc:drycc-database"
        )
        self.assertEqual(cluster_roles[0]["metadata"]["name"], "drycc:drycc-database")
        self.assertEqual(
            cluster_roles[0]["rules"],
            [
                {
                    "apiGroups": [""],
                    "resources": ["endpoints"],
                    "resourceNames": ["kubernetes"],
                    "verbs": ["get"],
                }
            ],
        )
        self.assertEqual(
            cluster_role_bindings[0]["roleRef"],
            {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": "drycc:drycc-database",
            },
        )
        self.assertEqual(
            cluster_role_bindings[0]["subjects"],
            [
                {
                    "kind": "ServiceAccount",
                    "name": "drycc-database",
                    "namespace": "drycc",
                }
            ],
        )

    def test_bypass_api_service_env_tracks_value(self):
        self.assertEqual(
            _database_env(self.default_rendered)[
                "PATRONI_KUBERNETES_BYPASS_API_SERVICE"
            ],
            "false",
        )
        self.assertEqual(
            _database_env(self.bypass_rendered)[
                "PATRONI_KUBERNETES_BYPASS_API_SERVICE"
            ],
            "true",
        )

    def test_endpoints_mode_remains_enabled(self):
        for label, rendered in (
            ("default", self.default_rendered),
            ("bypass", self.bypass_rendered),
        ):
            with self.subTest(label=label):
                self.assertEqual(
                    _database_env(rendered)["PATRONI_KUBERNETES_USE_ENDPOINTS"],
                    "true",
                )


if __name__ == "__main__":
    unittest.main()
