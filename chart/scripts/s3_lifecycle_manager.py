#!/usr/bin/env python3
"""
S3 Lifecycle Configuration Manager

This script manages S3 bucket lifecycle configurations with intelligent merging capabilities.
It can merge local configurations with existing remote configurations, preserving existing
rules while allowing local overrides.

Usage:
    python3 s3_lifecycle_manager.py apply <bucket_name> <config_file> [options]
    python3 s3_lifecycle_manager.py test [options]

Dependencies:
    pip install boto3

Version: 3.0 (Python with boto3)
"""

import json
import os
import sys
import copy
import tempfile
import argparse
import logging
from datetime import datetime, date, timezone
from typing import Dict, Any, Optional

try:
    import boto3
    from botocore.exceptions import ClientError, NoCredentialsError
except ImportError:
    print("Error: boto3 is required. Please install it with: pip install boto3")
    sys.exit(1)


class Colors:
    """ANSI color codes for terminal output."""
    RED = '\033[91m'
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    RESET = '\033[0m'

    @staticmethod
    def red(text: str) -> str:
        """Return text in red color."""
        return f"{Colors.RED}{text}{Colors.RESET}"

    @staticmethod
    def green(text: str) -> str:
        """Return text in green color."""
        return f"{Colors.GREEN}{text}{Colors.RESET}"

    @staticmethod
    def yellow(text: str) -> str:
        """Return text in yellow color."""
        return f"{Colors.YELLOW}{text}{Colors.RESET}"


class S3LifecycleManager:
    """Manages S3 bucket lifecycle configurations with intelligent merging."""

    def __init__(self, debug: bool = False, skip_aws_config: bool = False):
        """Initialize the lifecycle manager.

        Args:
            debug: Enable debug logging
            skip_aws_config: Skip AWS configuration setup (for testing)
        """
        self.debug = debug
        self.logger = self._setup_logging()
        self.s3_client = None

        if not skip_aws_config:
            self._setup_aws_client()

    def _setup_logging(self) -> logging.Logger:
        """Setup logging configuration."""
        logger = logging.getLogger('s3_lifecycle_manager')
        logger.setLevel(logging.DEBUG if self.debug else logging.INFO)

        # Clear existing handlers
        logger.handlers.clear()

        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            '%(asctime)s - %(levelname)s - %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S'
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)

        # Enable boto3/botocore HTTP request logging when debug is enabled
        if self.debug:
            # Enable detailed boto3 logging to see HTTP requests/responses
            boto3.set_stream_logger('boto3', logging.DEBUG)
            boto3.set_stream_logger('botocore', logging.DEBUG)
            # Enable HTTP wire logging (shows actual HTTP requests/responses including headers)
            boto3.set_stream_logger('urllib3.connectionpool', logging.DEBUG)
            logger.debug("Enabled boto3 HTTP request logging")

        return logger

    def _setup_aws_client(self) -> None:
        """Setup boto3 S3 client based on environment variables."""
        # Get AWS configuration from environment
        aws_access_key_id = os.getenv('AWS_ACCESS_KEY_ID')
        aws_secret_access_key = os.getenv('AWS_SECRET_ACCESS_KEY')
        aws_region = os.getenv('AWS_DEFAULT_REGION') or None
        s3_endpoint = os.getenv('S3_ENDPOINT')

        # Check required credentials and endpoint
        if not aws_access_key_id or not aws_secret_access_key or not s3_endpoint:
            missing = []
            if not aws_access_key_id:
                missing.append('AWS_ACCESS_KEY_ID')
            if not aws_secret_access_key:
                missing.append('AWS_SECRET_ACCESS_KEY')
            if not s3_endpoint:
                missing.append('S3_ENDPOINT')
            self.logger.error(f"Missing required environment variables: {', '.join(missing)}")
            sys.exit(1)

        # Setup client configuration
        client_config = {
            'aws_access_key_id': aws_access_key_id,
            'aws_secret_access_key': aws_secret_access_key,
        }

        # Only add region if specified
        if aws_region:
            client_config['region_name'] = aws_region

        # Add S3 endpoint (required)
        client_config['endpoint_url'] = s3_endpoint
        self.logger.info(f"Using S3 endpoint: {s3_endpoint}")

        # Add SSL verification settings (default: disabled)
        verify_ssl = os.getenv('AWS_VERIFY_SSL', 'false').lower() == 'true'
        ca_bundle = os.getenv('S3_CA_BUNDLE')

        if not verify_ssl:
            # SSL verification is disabled - always use False regardless of CA bundle
            client_config['verify'] = False
            self.logger.debug("SSL verification is disabled (default)")
            if ca_bundle:
                self.logger.warning(f"S3_CA_BUNDLE is set ({ca_bundle}) but SSL verification is disabled - CA bundle will be ignored")
        else:
            # SSL verification is enabled
            if ca_bundle:
                # Use custom CA bundle for verification
                client_config['verify'] = ca_bundle
                self.logger.info(f"SSL verification is enabled with custom CA Bundle: {ca_bundle}")
            else:
                # Use default system CA certificates
                client_config['verify'] = True
                self.logger.info("SSL verification is enabled with system CA certificates")

        try:
            self.s3_client = boto3.client('s3', **client_config)
            self.logger.debug("S3 client initialized successfully")
        except Exception as e:
            self.logger.error(f"Failed to initialize S3 client: {e}")
            sys.exit(1)

    def validate_lifecycle_config(self, config: Dict[str, Any]) -> bool:
        """Validate S3 lifecycle configuration.

        Args:
            config: Lifecycle configuration dictionary

        Returns:
            True if valid, False otherwise
        """
        if not config:
            return True  # Empty/null config is valid

        # Check for required Rules array
        if 'Rules' not in config:
            self.logger.error("Lifecycle configuration must have 'Rules' array")
            return False

        rules = config['Rules']
        if not isinstance(rules, list):
            self.logger.error("'Rules' must be an array")
            return False

        # Validate each rule
        for i, rule in enumerate(rules):
            if not isinstance(rule, dict):
                self.logger.error(f"Rule at index {i} must be an object")
                return False

            # Check required fields
            if 'ID' not in rule:
                self.logger.error(f"Rule at index {i} missing required 'ID' field")
                return False

            if 'Status' not in rule:
                self.logger.error(f"Rule at index {i} missing required 'Status' field")
                return False

            # Validate Status field
            if rule['Status'] not in ['Enabled', 'Disabled']:
                self.logger.error(f"Rule at index {i} has invalid Status '{rule['Status']}' (must be 'Enabled' or 'Disabled')")
                return False

        return True

    @staticmethod
    def _json_default(value: Any) -> Any:
        """JSON serializer for objects not serializable by default (e.g., datetime)."""
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        return str(value)

    def normalize_rule_to_v2(self, rule: Dict[str, Any], log_conversions: bool = True) -> Dict[str, Any]:
        """Normalize an S3 lifecycle rule from legacy V1 format to V2 Filter format.

        In S3/OBS Lifecycle V2, base-level 'Prefix' cannot be mixed with 'Filter'.
        This converts any V1 rule (base-level 'Prefix' or missing 'Filter') into
        a V2 rule using 'Filter': {'Prefix': ...}.

        Args:
            rule: Lifecycle rule dictionary
            log_conversions: Whether to log conversion messages

        Returns:
            Deep-copied lifecycle rule normalized to V2 format
        """
        normalized = copy.deepcopy(rule)
        rule_id = normalized.get('ID', '<unnamed>')

        # Convert legacy singular V1 transition keys if present
        if 'Transition' in normalized and 'Transitions' not in normalized:
            transition = normalized.pop('Transition')
            normalized['Transitions'] = transition if isinstance(transition, list) else [transition]
            if log_conversions:
                self.logger.debug(f"Converted legacy 'Transition' to 'Transitions' for rule '{rule_id}'")

        if 'NoncurrentVersionTransition' in normalized and 'NoncurrentVersionTransitions' not in normalized:
            nc_transition = normalized.pop('NoncurrentVersionTransition')
            normalized['NoncurrentVersionTransitions'] = (
                nc_transition if isinstance(nc_transition, list) else [nc_transition]
            )
            if log_conversions:
                self.logger.debug(
                    f"Converted legacy 'NoncurrentVersionTransition' to 'NoncurrentVersionTransitions' for rule '{rule_id}'"
                )

        if 'Prefix' in normalized:
            prefix = normalized.pop('Prefix')
            prefix_value = '' if prefix is None else prefix

            if 'Filter' not in normalized or normalized['Filter'] is None:
                normalized['Filter'] = {'Prefix': prefix_value}
                if log_conversions:
                    self.logger.info(
                        f"Converted V1 rule '{rule_id}' (Prefix='{prefix_value}') to V2 Filter format"
                    )
            elif isinstance(normalized['Filter'], dict) and not normalized['Filter']:
                normalized['Filter'] = {'Prefix': prefix_value}
                if log_conversions:
                    self.logger.info(
                        f"Merged base-level Prefix='{prefix_value}' into empty Filter for rule '{rule_id}'"
                    )
            else:
                if log_conversions:
                    self.logger.warning(
                        f"Rule '{rule_id}' contained both base-level 'Prefix' and 'Filter'; removed base-level 'Prefix'"
                    )
        elif 'Filter' not in normalized or normalized['Filter'] is None:
            # Rule without Filter and without Prefix (whole-bucket V1 rule) -> V2 whole-bucket Filter
            normalized['Filter'] = {'Prefix': ''}
            if log_conversions:
                self.logger.info(
                    f"Converted rule '{rule_id}' without 'Filter' to V2 whole-bucket Filter"
                )
        elif isinstance(normalized['Filter'], dict) and not normalized['Filter']:
            # Normalize empty Filter {} to {'Prefix': ''} for broad S3/Huawei OBS compatibility
            normalized['Filter'] = {'Prefix': ''}

        return normalized

    def normalize_lifecycle_config_to_v2(self, config: Dict[str, Any],
                                         log_conversions: bool = True) -> Dict[str, Any]:
        """Normalize all rules in a lifecycle configuration to S3 Lifecycle V2 format.

        Also strips non-rule response metadata keys (e.g. TransitionDefaultMinimumObjectSize)
        so the returned dict is safe to send to put_bucket_lifecycle_configuration.

        Args:
            config: Lifecycle configuration dictionary
            log_conversions: Whether to log conversion messages

        Returns:
            V2-normalized lifecycle configuration dictionary
        """
        if not config:
            return {}

        rules = config.get('Rules', [])
        return {
            'Rules': [
                self.normalize_rule_to_v2(rule, log_conversions=log_conversions)
                for rule in rules
            ]
        }

    def merge_lifecycle_configs(self, local_config: Dict[str, Any],
                              remote_config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Merge local and remote lifecycle configurations intelligently in V2 format.

        Merge Logic:
        - All rules (both local and remote) are normalized from V1 ('Prefix') to V2 ('Filter')
          to avoid 'base level prefix cannot be used in lifecycle v2' errors.
        - If remote has no configuration (None): use V2-normalized local configuration
        - If remote has configuration:
          - Remote rules without matching local rule ID: keep remote rules (normalized to V2)
          - Remote rules with matching local rule ID: override with local rules (normalized to V2)
          - Local rules not in remote: add to final configuration (normalized to V2)

        Args:
            local_config: Local lifecycle configuration
            remote_config: Remote lifecycle configuration (can be None)

        Returns:
            Merged V2 lifecycle configuration dictionary
        """
        self.logger.debug("Starting lifecycle configuration merge")
        normalized_local = self.normalize_lifecycle_config_to_v2(local_config)

        # If remote config is None (explicitly no existing lifecycle config), use local config
        if remote_config is None:
            self.logger.debug("No remote configuration found, using local configuration")
            return normalized_local

        if not isinstance(remote_config, dict) or 'Rules' not in remote_config or not isinstance(remote_config['Rules'], list):
            raise ValueError(
                "Remote lifecycle configuration is missing valid 'Rules' list; "
                "aborting merge to prevent overwriting existing policies"
            )

        # Extract and normalize rules arrays from both configurations
        local_rules = normalized_local.get('Rules', [])
        remote_rules = [self.normalize_rule_to_v2(rule) for rule in remote_config.get('Rules', [])]

        self.logger.debug(f"Local rules count: {len(local_rules)}")
        self.logger.debug(f"Remote rules count: {len(remote_rules)}")

        # Step 1: Start with all local rules (these will override any remote rules with same ID)
        merged_rules = list(local_rules)
        local_rule_ids = {rule['ID'] for rule in local_rules if 'ID' in rule}

        self.logger.debug(f"Local rule IDs: {local_rule_ids}")

        # Step 2: Add remote rules that don't have matching local rule IDs
        for remote_rule in remote_rules:
            remote_rule_id = remote_rule.get('ID')

            if remote_rule_id is None or remote_rule_id not in local_rule_ids:
                # Remote rule doesn't exist in local, add it to merged rules
                merged_rules.append(remote_rule)
                self.logger.debug(f"Adding remote rule ID '{remote_rule_id}' (not in local config)")
            else:
                self.logger.debug(f"Skipping remote rule ID '{remote_rule_id}' (overridden by local config)")

        # Step 3: Build clean V2 lifecycle configuration
        merged_config = {'Rules': merged_rules}

        self.logger.debug(f"Final merged rules count: {len(merged_rules)}")
        self.logger.debug("Merge completed successfully")

        return merged_config

    def get_current_lifecycle_config(self, bucket_name: str) -> Optional[Dict[str, Any]]:
        """Get current lifecycle configuration from S3 bucket.

        Args:
            bucket_name: S3 bucket name

        Returns:
            Current lifecycle configuration or None if NoSuchLifecycleConfiguration
        """
        try:
            self.logger.debug(f"Getting lifecycle configuration for bucket: {bucket_name}")
            response = self.s3_client.get_bucket_lifecycle_configuration(Bucket=bucket_name)

            # Remove ResponseMetadata and return only the configuration
            config = {k: v for k, v in response.items() if k != 'ResponseMetadata'}

            # Guard against HTTP 200 responses where XML parsing yields no 'Rules'
            # (which would otherwise look empty and silently overwrite existing remote rules)
            if 'Rules' not in config or not isinstance(config['Rules'], list) or len(config['Rules']) == 0:
                raise ValueError(
                    f"Unexpected response from get_bucket_lifecycle_configuration for bucket '{bucket_name}': "
                    "HTTP 200 returned without non-empty 'Rules'. Aborting to prevent overwriting existing policies."
                )

            return config

        except ClientError as e:
            error_code = e.response.get('Error', {}).get('Code', '')
            if error_code == 'NoSuchLifecycleConfiguration':
                self.logger.info("No existing lifecycle configuration found")
                return None
            else:
                self.logger.error(f"Failed to get lifecycle configuration: {e}")
                raise
        except Exception as e:
            self.logger.error(f"Unexpected error getting lifecycle configuration: {e}")
            raise

    def apply_lifecycle_config(self, bucket_name: str, config: Dict[str, Any]) -> bool:
        """Apply lifecycle configuration to S3 bucket.

        Args:
            bucket_name: S3 bucket name
            config: Lifecycle configuration to apply

        Returns:
            True if successful, False otherwise
        """
        try:
            self.logger.debug(f"Applying lifecycle configuration to bucket: {bucket_name}")

            self.s3_client.put_bucket_lifecycle_configuration(
                Bucket=bucket_name,
                LifecycleConfiguration=config
            )

            self.logger.info(Colors.green("SUCCESS: Lifecycle configuration updated successfully"))
            return True

        except ClientError as e:
            self.logger.error(Colors.red(f"ERROR: Failed to update lifecycle configuration: {e}"))
            return False
        except Exception as e:
            self.logger.error(Colors.red(f"ERROR: Unexpected error applying lifecycle configuration: {e}"))
            return False

    def load_config_file(self, config_file: str) -> Dict[str, Any]:
        """Load lifecycle configuration from file.

        Args:
            config_file: Path to configuration file

        Returns:
            Configuration dictionary
        """
        try:
            with open(config_file, 'r') as f:
                config = json.load(f)

            if not self.validate_lifecycle_config(config):
                raise ValueError("Invalid lifecycle configuration")

            self.logger.info("Expected lifecycle configuration loaded and validated")
            return config

        except FileNotFoundError:
            self.logger.error(f"Lifecycle config file not found: {config_file}")
            raise
        except json.JSONDecodeError as e:
            self.logger.error(f"Invalid JSON in lifecycle config file: {config_file} - {e}")
            raise
        except Exception as e:
            self.logger.error(f"Failed to load config file: {e}")
            raise

    def apply_lifecycle_management(self, bucket_name: str, config_file: str) -> bool:
        """Apply lifecycle management to a bucket with intelligent merging.

        Args:
            bucket_name: S3 bucket name
            config_file: Path to local configuration file

        Returns:
            True if successful, False otherwise
        """
        self.logger.info("Starting S3 Lifecycle Check for Single Bucket")
        self.logger.info("=" * 50)
        self.logger.info(f"Timestamp: {datetime.now()}")
        self.logger.info("Script Version: 2.1 (Python with boto3)")

        # Display configuration
        self.logger.info("")
        self.logger.info("Configuration:")
        self.logger.info(f"   Bucket: {bucket_name}")
        self.logger.info(f"   Lifecycle Config File: {config_file}")
        self.logger.info(f"   Endpoint: {os.getenv('S3_ENDPOINT')}")
        self.logger.info(f"   Access Key: {os.getenv('AWS_ACCESS_KEY_ID', '')[:8]}***")
        self.logger.info(f"   Region: {os.getenv('AWS_DEFAULT_REGION') or 'default'}")

        # Load expected configuration
        self.logger.info("")
        self.logger.info("Loading expected lifecycle configuration...")
        try:
            local_config = self.load_config_file(config_file)
            # 1. Show local policy file
            self.logger.debug("")
            self.logger.debug("=" * 50)
            self.logger.debug("1. LOCAL POLICY FILE:")
            self.logger.debug("=" * 50)
            self.logger.debug(json.dumps(local_config, indent=2, default=self._json_default))
            self.logger.debug("=" * 50)
        except Exception as e:
            self.logger.error(f"Failed to load local lifecycle configuration: {e}")
            return False

        # Get current configuration
        self.logger.info("")
        self.logger.info("Getting current lifecycle configuration...")
        try:
            remote_config = self.get_current_lifecycle_config(bucket_name)
            # 2. Show remote policy file
            self.logger.debug("")
            self.logger.debug("=" * 50)
            self.logger.debug("2. CURRENT REMOTE POLICY FILE:")
            self.logger.debug("=" * 50)
            if remote_config:
                self.logger.debug(json.dumps(remote_config, indent=2, default=self._json_default))
            else:
                self.logger.debug("No remote configuration found")
            self.logger.debug("=" * 50)
        except Exception as e:
            self.logger.error(f"Aborting due to error retrieving current lifecycle configuration: {e}")
            return False

        # Merge configurations (and normalize any V1 rules to V2)
        self.logger.info("")
        self.logger.info("Merging configurations...")
        try:
            merged_config = self.merge_lifecycle_configs(local_config, remote_config)
        except Exception as e:
            self.logger.error(f"Failed to merge lifecycle configurations: {e}")
            return False
        # 3. Show merged policy file
        self.logger.debug("")
        self.logger.debug("=" * 50)
        self.logger.debug("3. MERGED POLICY FILE:")
        self.logger.debug("=" * 50)
        self.logger.debug(json.dumps(merged_config, indent=2, default=self._json_default))
        self.logger.debug("=" * 50)

        # Compare current with merged configuration
        config_updated = False
        if self._configs_equal(remote_config, merged_config):
            self.logger.info(Colors.green("SUCCESS: Lifecycle configuration is up to date (no changes needed after merge)"))
        else:
            self.logger.info("INFO: Lifecycle configuration will be updated with merged rules")

            # Create backup if current config exists
            if remote_config:
                backup_file = f"/tmp/lifecycle-backup-{bucket_name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
                try:
                    with open(backup_file, 'w') as f:
                        json.dump(remote_config, f, indent=2, default=self._json_default)
                    self.logger.info(f"Current configuration backed up to: {backup_file}")
                except Exception as e:
                    self.logger.warning(f"Failed to create backup: {e}")

            # Apply new configuration
            self.logger.info("")
            self.logger.info("Updating lifecycle configuration...")

            if not self.apply_lifecycle_config(bucket_name, merged_config):
                return False

            # Verify the update
            self.logger.info("Verifying update...")
            try:
                updated_config = self.get_current_lifecycle_config(bucket_name)

                # 4. Show current effective configuration after update
                self.logger.debug("")
                self.logger.debug("=" * 50)
                self.logger.debug("4. CURRENT EFFECTIVE POLICY AFTER UPDATE:")
                self.logger.debug("=" * 50)
                if updated_config:
                    self.logger.debug(json.dumps(updated_config, indent=2, default=self._json_default))
                else:
                    self.logger.debug("No lifecycle configuration found in S3")
                self.logger.debug("=" * 50)

                if self._configs_equal(updated_config, merged_config):
                    self.logger.info(Colors.green("SUCCESS: Configuration update verified"))
                    config_updated = True
                else:
                    self.logger.error(Colors.red("ERROR: Configuration update verification failed"))
                    return False
            except Exception as e:
                self.logger.error(Colors.red(f"ERROR: Failed to verify configuration update: {e}"))
                return False

        # Print summary
        self.logger.info("")
        self.logger.info(f"Lifecycle housekeeping completed for bucket: {bucket_name}")
        self.logger.info("=" * 50)
        self.logger.info("Summary:")
        self.logger.info(f"  - Bucket: {bucket_name}")
        if config_updated:
            self.logger.info("  - Configuration Status: UPDATED")
        else:
            self.logger.info("  - Configuration Status: UP TO DATE")
        self.logger.info("  - Status: SUCCESS")
        self.logger.info(f"  - Timestamp: {datetime.now()}")

        return True

    def _configs_equal(self, config1: Optional[Dict[str, Any]],
                      config2: Optional[Dict[str, Any]]) -> bool:
        """Compare two configurations for deep, order-independent semantic equality.

        Normalizes rules to canonical V2 form before comparing so that:
        - Extra top-level S3 response metadata (e.g. TransitionDefaultMinimumObjectSize)
          is ignored.
        - Equivalent whole-bucket / prefix forms (missing Filter, Prefix='', Filter={},
          Filter={'Prefix': ''}, and Prefix='x/' vs Filter={'Prefix': 'x/'}) compare
          equal. This is required for S3-compatible providers such as Huawei OBS that
          accept Filter={'Prefix': ''} on PUT but omit Filter on GET (e.g. for
          whole-bucket AbortIncompleteMultipartUpload rules).
        - Datetime values and dict/list ordering differences are handled cleanly.

        Args:
            config1: First configuration
            config2: Second configuration

        Returns:
            True if configurations are semantically equal, False otherwise
        """
        def canonicalize_top_level(config: Any) -> Any:
            if isinstance(config, dict) and 'Rules' in config and isinstance(config['Rules'], list):
                return {
                    'Rules': [
                        self.normalize_rule_to_v2(rule, log_conversions=False)
                        if isinstance(rule, dict) else rule
                        for rule in config['Rules']
                    ]
                }
            return config

        def normalize_value(value: Any, parent_key: Optional[str] = None) -> Any:
            """Recursively normalize dictionaries, unordered lists, and datetime values."""
            if isinstance(value, (datetime, date)):
                return value.isoformat()

            if isinstance(value, dict):
                # In S3 V2, empty Filter {} is semantically equivalent to {'Prefix': ''}
                if parent_key == 'Filter' and not value:
                    return {'Prefix': ''}
                return {
                    key: normalize_value(nested_value, parent_key=key)
                    for key, nested_value in sorted(value.items())
                }

            if isinstance(value, list):
                normalized_items = [normalize_value(item) for item in value]
                return sorted(
                    normalized_items,
                    key=lambda item: json.dumps(
                        item,
                        sort_keys=True,
                        separators=(',', ':'),
                        ensure_ascii=False,
                        default=self._json_default
                    )
                )

            return value

        def normalize_config(config: Any) -> str:
            return json.dumps(
                normalize_value(canonicalize_top_level(config)),
                sort_keys=True,
                separators=(',', ':'),
                ensure_ascii=False,
                default=self._json_default
            )

        return normalize_config(config1) == normalize_config(config2)

    def run_tests(self) -> bool:
        """Run comprehensive tests for the lifecycle merge functionality.

        Returns:
            True if all tests pass, False otherwise
        """
        self.logger.info("Testing S3 Lifecycle Policy Merge Functionality")
        self.logger.info("=" * 50)

        test_cases = [
            self._test_case_1_no_remote_config,
            self._test_case_2_no_conflicts,
            self._test_case_3_with_conflicts,
            self._test_case_4_validation,
            self._test_case_5_order_independent_comparison,
            self._test_case_6_v1_to_v2_conversion_and_update,
            self._test_case_7_defensive_safety_checks,
            self._test_case_8_huawei_obs_multipart_no_filter_on_get
        ]

        for i, test_case in enumerate(test_cases, 1):
            try:
                self.logger.info("")
                if not test_case():
                    self.logger.error(Colors.red(f"FAILED: Test Case {i} failed"))
                    return False
                self.logger.info(Colors.green(f"PASSED: Test Case {i} passed"))
            except Exception as e:
                self.logger.error(Colors.red(f"FAILED: Test Case {i} failed with exception: {e}"))
                return False

        self.logger.info("")
        self.logger.info(Colors.green("SUCCESS: All tests passed!"))
        self.logger.info("The merge functionality is working correctly.")
        return True

    def _test_case_1_no_remote_config(self) -> bool:
        """Test Case 1: Remote has no configuration."""
        self.logger.info("Test Case 1: Remote has no configuration")
        self.logger.info("-" * 40)

        local_config = {
            "Rules": [
                {
                    "ID": "local-rule-1",
                    "Status": "Enabled",
                    "Filter": {"Prefix": "logs/"},
                    "Expiration": {"Days": 30}
                }
            ]
        }

        remote_config = None

        self.logger.info(f"Local config: {json.dumps(local_config)}")
        self.logger.info(f"Remote config: {remote_config}")

        result = self.merge_lifecycle_configs(local_config, remote_config)
        self.logger.info("Merged result:")
        self.logger.info(json.dumps(result, indent=2))

        # Verify result equals local config
        return self._configs_equal(result, local_config)

    def _test_case_2_no_conflicts(self) -> bool:
        """Test Case 2: Remote has config, no ID conflicts."""
        self.logger.info("Test Case 2: Remote has config, no ID conflicts")
        self.logger.info("-" * 48)

        local_config = {
            "Rules": [
                {
                    "ID": "local-rule-1",
                    "Status": "Enabled",
                    "Filter": {"Prefix": "logs/"},
                    "Expiration": {"Days": 30}
                }
            ]
        }

        remote_config = {
            "Rules": [
                {
                    "ID": "remote-rule-1",
                    "Status": "Enabled",
                    "Filter": {"Prefix": "data/"},
                    "Expiration": {"Days": 60}
                }
            ]
        }

        result = self.merge_lifecycle_configs(local_config, remote_config)
        self.logger.info("Merged result:")
        self.logger.info(json.dumps(result, indent=2))

        # Verify result has both rules
        if len(result['Rules']) != 2:
            return False

        rule_ids = {rule['ID'] for rule in result['Rules']}
        return rule_ids == {'local-rule-1', 'remote-rule-1'}

    def _test_case_3_with_conflicts(self) -> bool:
        """Test Case 3: Remote has config with ID conflict."""
        self.logger.info("Test Case 3: Remote has config with ID conflict")
        self.logger.info("-" * 48)

        local_config = {
            "Rules": [
                {
                    "ID": "shared-rule",
                    "Status": "Enabled",
                    "Filter": {"Prefix": "logs/"},
                    "Expiration": {"Days": 30}
                }
            ]
        }

        remote_config = {
            "Rules": [
                {
                    "ID": "shared-rule",
                    "Status": "Disabled",
                    "Filter": {"Prefix": "old-logs/"},
                    "Expiration": {"Days": 90}
                },
                {
                    "ID": "remote-only-rule",
                    "Status": "Enabled",
                    "Filter": {"Prefix": "backups/"},
                    "Expiration": {"Days": 365}
                }
            ]
        }

        result = self.merge_lifecycle_configs(local_config, remote_config)
        self.logger.info("Merged result:")
        self.logger.info(json.dumps(result, indent=2))

        # Verify that local rule overrode remote rule with same ID
        shared_rule = next((rule for rule in result['Rules'] if rule['ID'] == 'shared-rule'), None)
        if not shared_rule or shared_rule['Expiration']['Days'] != 30:
            self.logger.error("Local rule did not override remote rule correctly")
            return False

        # Verify that remote-only rule was preserved
        remote_only_rule = next((rule for rule in result['Rules'] if rule['ID'] == 'remote-only-rule'), None)
        if not remote_only_rule:
            self.logger.error("Remote-only rule was not preserved")
            return False

        self.logger.info(Colors.green("SUCCESS: Local rule correctly overrode remote rule"))
        self.logger.info(Colors.green("SUCCESS: Remote-only rule was preserved"))

        return True

    def _test_case_4_validation(self) -> bool:
        """Test Case 4: Configuration validation."""
        self.logger.info("Test Case 4: Configuration validation")
        self.logger.info("-" * 40)

        # Test valid configuration
        valid_config = {
            "Rules": [
                {
                    "ID": "test-rule",
                    "Status": "Enabled",
                    "Filter": {"Prefix": "test/"},
                    "Expiration": {"Days": 30}
                }
            ]
        }

        if not self.validate_lifecycle_config(valid_config):
            self.logger.error("Valid configuration was rejected")
            return False

        # Test invalid configurations
        invalid_configs = [
            {"Rules": [{"Status": "Enabled"}]},  # Missing ID
            {"Rules": [{"ID": "test"}]},         # Missing Status
            {"Rules": [{"ID": "test", "Status": "Invalid"}]},  # Invalid Status
            {"NotRules": []},                    # Missing Rules array
        ]

        for i, invalid_config in enumerate(invalid_configs):
            if self.validate_lifecycle_config(invalid_config):
                self.logger.error(f"Invalid configuration {i+1} was accepted")
                return False

        self.logger.info(Colors.green("SUCCESS: Configuration validation working correctly"))
        return True

    def _test_case_5_order_independent_comparison(self) -> bool:
        """Test Case 5: Deep comparison ignores list and dictionary order."""
        self.logger.info("Test Case 5: Order-independent deep comparison")
        self.logger.info("-" * 48)

        config1 = {
            "Rules": [
                {
                    "ID": "rule-1",
                    "Status": "Enabled",
                    "Transitions": [
                        {"Days": 30, "StorageClass": "STANDARD_IA"},
                        {"Days": 90, "StorageClass": "GLACIER"}
                    ]
                },
                {"ID": "rule-2", "Status": "Disabled"}
            ]
        }
        config2 = {
            "Rules": [
                {"Status": "Disabled", "ID": "rule-2"},
                {
                    "Transitions": [
                        {"StorageClass": "GLACIER", "Days": 90},
                        {"StorageClass": "STANDARD_IA", "Days": 30}
                    ],
                    "Status": "Enabled",
                    "ID": "rule-1"
                }
            ]
        }

        if not self._configs_equal(config1, config2):
            self.logger.error("Equivalent reordered configurations were considered different")
            return False

        different_config = {
            "Rules": [
                {"ID": "rule-1", "Status": "Disabled"},
                {"ID": "rule-2", "Status": "Disabled"}
            ]
        }
        if self._configs_equal(config1, different_config):
            self.logger.error("Configurations with different values were considered equal")
            return False

        duplicate_rule_config = {
            "Rules": config1["Rules"] + [config1["Rules"][0]]
        }
        if self._configs_equal(config1, duplicate_rule_config):
            self.logger.error("Configurations with different duplicate counts were considered equal")
            return False

        if self._configs_equal(None, {}) or self._configs_equal([], {}):
            self.logger.error("Different empty value types were considered equal")
            return False

        self.logger.info(Colors.green("SUCCESS: Deep comparison ignores order and detects value changes"))
        return True

    def _test_case_6_v1_to_v2_conversion_and_update(self) -> bool:
        """Test Case 6: Convert V1 rules (without Filter / with base-level Prefix) to V2 and update."""
        self.logger.info("Test Case 6: Convert V1 rules to V2 and update")
        self.logger.info("-" * 48)

        class StrictV2MockS3Client:
            """Mock S3 client enforcing S3/OBS Lifecycle V2 rules."""

            def __init__(self, initial_rules):
                self.rules = copy.deepcopy(initial_rules)
                self.put_count = 0

            def get_bucket_lifecycle_configuration(self, Bucket):
                return {
                    'ResponseMetadata': {'HTTPStatusCode': 200},
                    'Rules': copy.deepcopy(self.rules)
                }

            def put_bucket_lifecycle_configuration(self, Bucket, LifecycleConfiguration):
                rules = LifecycleConfiguration.get('Rules', [])
                has_filter = any('Filter' in r for r in rules)
                has_base_prefix = any('Prefix' in r for r in rules)
                if has_filter and has_base_prefix:
                    raise ClientError(
                        {
                            'Error': {
                                'Code': 'MalformedXML',
                                'Message': 'base level prefix cannot be used in lifecycle v2. '
                                           'prefix are only supported in the filter.'
                            }
                        },
                        'PutBucketLifecycleConfiguration'
                    )
                if any('Prefix' in r or 'Filter' not in r for r in rules):
                    raise ClientError(
                        {
                            'Error': {
                                'Code': 'MalformedXML',
                                'Message': 'All rules must use Lifecycle V2 Filter format.'
                            }
                        },
                        'PutBucketLifecycleConfiguration'
                    )
                self.rules = copy.deepcopy(rules)
                self.put_count += 1
                return {'ResponseMetadata': {'HTTPStatusCode': 200}}

        # 6A: Remote has V1 rules (base-level Prefix, empty Prefix, and missing Filter); local has V2 + V1
        initial_v1_remote = [
            {
                "ID": "obs-v1-prefix",
                "Status": "Enabled",
                "Prefix": "archive/",
                "Expiration": {"Days": 365}
            },
            {
                "ID": "obs-v1-empty-prefix",
                "Status": "Enabled",
                "Prefix": "",
                "Expiration": {"Days": 730}
            },
            {
                "ID": "obs-v1-no-filter",
                "Status": "Enabled",
                "Expiration": {"Days": 180}
            }
        ]
        local_config = {
            "Rules": [
                {
                    "ID": "temp-cleanup",
                    "Status": "Enabled",
                    "Filter": {"Prefix": "temp/"},
                    "Expiration": {"Days": 7}
                },
                {
                    "ID": "local-v1-rule",
                    "Status": "Enabled",
                    "Prefix": "cache/",
                    "Expiration": {"Days": 3}
                }
            ]
        }

        prev_client = self.s3_client
        fd, config_path = tempfile.mkstemp(prefix="test-v1-to-v2-", suffix=".json")
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump(local_config, f)

            mock_s3 = StrictV2MockS3Client(initial_v1_remote)
            self.s3_client = mock_s3

            # First apply: converts all V1 rules to V2 and updates
            if not self.apply_lifecycle_management("test-obs-bucket", config_path):
                self.logger.error("Failed to convert V1 rules to V2 and apply update")
                return False

            if mock_s3.put_count != 1:
                self.logger.error(f"Expected 1 PUT operation, got {mock_s3.put_count}")
                return False

            rules_by_id = {rule['ID']: rule for rule in mock_s3.rules}
            expected_filters = {
                "obs-v1-prefix": {"Prefix": "archive/"},
                "obs-v1-empty-prefix": {"Prefix": ""},
                "obs-v1-no-filter": {"Prefix": ""},
                "temp-cleanup": {"Prefix": "temp/"},
                "local-v1-rule": {"Prefix": "cache/"},
            }
            if set(rules_by_id.keys()) != set(expected_filters.keys()):
                self.logger.error(f"Unexpected merged rule IDs: {set(rules_by_id.keys())}")
                return False

            for rule_id, expected_filter in expected_filters.items():
                rule = rules_by_id[rule_id]
                if 'Prefix' in rule:
                    self.logger.error(f"Rule '{rule_id}' still contains base-level 'Prefix'")
                    return False
                if rule.get('Filter') != expected_filter:
                    self.logger.error(
                        f"Rule '{rule_id}' Filter mismatch: expected {expected_filter}, got {rule.get('Filter')}"
                    )
                    return False

            # Second apply: verify idempotency (no additional PUT needed)
            if not self.apply_lifecycle_management("test-obs-bucket", config_path):
                self.logger.error("Second apply failed during reentrancy check")
                return False

            if mock_s3.put_count != 1:
                self.logger.error(f"Expected idempotent second run (1 PUT total), got {mock_s3.put_count}")
                return False

            # 6B: Remote has a V1 rule with changed Days -> updates and upgrades to V2
            single_local = {
                "Rules": [
                    {
                        "ID": "temp-cleanup",
                        "Status": "Enabled",
                        "Filter": {"Prefix": "temp/"},
                        "Expiration": {"Days": 7}
                    }
                ]
            }
            with open(config_path, 'w') as f:
                json.dump(single_local, f)

            mock_s3_upgrade = StrictV2MockS3Client([
                {
                    "ID": "temp-cleanup",
                    "Status": "Enabled",
                    "Prefix": "temp/",
                    "Expiration": {"Days": 90}
                }
            ])
            self.s3_client = mock_s3_upgrade

            if not self.apply_lifecycle_management("test-obs-upgrade", config_path):
                self.logger.error("Failed to update and upgrade remote V1 rule to V2")
                return False

            if mock_s3_upgrade.put_count != 1:
                self.logger.error(f"Expected 1 PUT to update V1 rule to V2, got {mock_s3_upgrade.put_count}")
                return False

            upgraded = mock_s3_upgrade.rules[0]
            if ('Prefix' in upgraded or
                    upgraded.get('Filter') != {'Prefix': 'temp/'} or
                    upgraded.get('Expiration') != {'Days': 7}):
                self.logger.error(f"Rule was not properly updated and upgraded to V2: {upgraded}")
                return False

            self.logger.info(Colors.green("SUCCESS: V1 rules converted to V2, updated, and verified idempotently"))
            return True
        finally:
            self.s3_client = prev_client
            if os.path.exists(config_path):
                os.remove(config_path)

    def _test_case_7_defensive_safety_checks(self) -> bool:
        """Test Case 7: Guard against empty HTTP 200 wipeout, response metadata, datetime, and missing ID."""
        self.logger.info("Test Case 7: Defensive safety checks")
        self.logger.info("-" * 40)

        class Empty200MockS3Client:
            def __init__(self):
                self.put_count = 0

            def get_bucket_lifecycle_configuration(self, Bucket):
                # Simulates HTTP 200 where XML was not parsed into 'Rules'
                return {'ResponseMetadata': {'HTTPStatusCode': 200}}

            def put_bucket_lifecycle_configuration(self, Bucket, LifecycleConfiguration):
                self.put_count += 1
                return {'ResponseMetadata': {'HTTPStatusCode': 200}}

        local_config = {
            "Rules": [
                {
                    "ID": "temp-cleanup",
                    "Status": "Enabled",
                    "Filter": {"Prefix": "temp/"},
                    "Expiration": {"Days": 7}
                }
            ]
        }

        prev_client = self.s3_client
        fd, config_path = tempfile.mkstemp(prefix="test-safety-", suffix=".json")
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump(local_config, f)

            # 7A: HTTP 200 without Rules must abort without calling PUT
            empty_mock = Empty200MockS3Client()
            self.s3_client = empty_mock
            if self.apply_lifecycle_management("test-empty-200", config_path):
                self.logger.error("Expected apply to fail when GET returns HTTP 200 without 'Rules'")
                return False
            if empty_mock.put_count != 0:
                self.logger.error("PUT was called despite missing 'Rules' in HTTP 200 response!")
                return False

            # 7B: Extra top-level metadata and empty Filter {} vs {'Prefix': ''} are treated as equal
            remote_with_meta = {
                "TransitionDefaultMinimumObjectSize": "all_storage_classes_128K",
                "Rules": [
                    {
                        "ID": "bucket-wide",
                        "Status": "Enabled",
                        "Filter": {},
                        "Expiration": {"Days": 30}
                    }
                ]
            }
            merged_clean = {
                "Rules": [
                    {
                        "ID": "bucket-wide",
                        "Status": "Enabled",
                        "Filter": {"Prefix": ""},
                        "Expiration": {"Days": 30}
                    }
                ]
            }
            if not self._configs_equal(remote_with_meta, merged_clean):
                self.logger.error("Extra top-level metadata or Filter {} broke equality comparison")
                return False

            # 7C: Remote rules with datetime Expiration.Date and missing ID merge cleanly without crashing
            remote_edge = {
                "Rules": [
                    {
                        "ID": "date-rule",
                        "Status": "Enabled",
                        "Prefix": "compliance/",
                        "Expiration": {"Date": datetime(2028, 1, 1, tzinfo=timezone.utc)}
                    },
                    {
                        "Status": "Enabled",
                        "Prefix": "unnamed/",
                        "Expiration": {"Days": 90}
                    }
                ]
            }
            merged_edge = self.merge_lifecycle_configs(local_config, remote_edge)
            if len(merged_edge['Rules']) != 3:
                self.logger.error(f"Expected 3 merged rules, got {len(merged_edge['Rules'])}")
                return False
            if any('Prefix' in r or 'Filter' not in r for r in merged_edge['Rules']):
                self.logger.error("Edge remote rules were not all normalized to V2")
                return False
            # Ensure _configs_equal handles datetime without TypeError
            if not self._configs_equal(merged_edge, copy.deepcopy(merged_edge)):
                self.logger.error("Datetime equality check failed")
                return False

            self.logger.info(Colors.green("SUCCESS: All defensive safety checks passed"))
            return True
        finally:
            self.s3_client = prev_client
            if os.path.exists(config_path):
                os.remove(config_path)

    def _test_case_8_huawei_obs_multipart_no_filter_on_get(self) -> bool:
        """Test Case 8: Huawei OBS omits Filter on GET for whole-bucket multipart rule after V2 PUT."""
        self.logger.info("Test Case 8: Huawei OBS whole-bucket multipart rule (no Filter returned on GET)")
        self.logger.info("-" * 72)

        class HuaweiOBSMockS3Client:
            """Simulates Huawei OBS: requires V2 Filter on PUT, strips Filter on GET for empty prefix."""

            def __init__(self, initial_rules, get_empty_mode: str = "omit_filter"):
                self.rules = copy.deepcopy(initial_rules)
                self.get_empty_mode = get_empty_mode
                self.put_count = 0
                self.last_put_rules = []

            def get_bucket_lifecycle_configuration(self, Bucket):
                returned = []
                for rule in self.rules:
                    r = copy.deepcopy(rule)
                    filt = r.get('Filter')
                    if isinstance(filt, dict) and (not filt or filt == {'Prefix': ''}):
                        r.pop('Filter', None)
                        if self.get_empty_mode == "base_prefix":
                            r['Prefix'] = ''
                    returned.append(r)
                return {
                    'ResponseMetadata': {'HTTPStatusCode': 200},
                    'Rules': returned
                }

            def put_bucket_lifecycle_configuration(self, Bucket, LifecycleConfiguration):
                rules = LifecycleConfiguration.get('Rules', [])
                if any('Prefix' in r or 'Filter' not in r for r in rules):
                    raise ClientError(
                        {
                            'Error': {
                                'Code': 'MalformedXML',
                                'Message': 'base level prefix cannot be used in lifecycle v2. '
                                           'prefix are only supported in the filter.'
                            }
                        },
                        'PutBucketLifecycleConfiguration'
                    )
                self.last_put_rules = copy.deepcopy(rules)
                self.rules = copy.deepcopy(rules)
                self.put_count += 1
                return {'ResponseMetadata': {'HTTPStatusCode': 200}}

        local_config = {
            "Rules": [
                {
                    "ID": "temp-cleanup",
                    "Status": "Enabled",
                    "Filter": {"Prefix": "temp/"},
                    "Expiration": {"Days": 7}
                },
                {
                    "ID": "logs-cleanup",
                    "Status": "Enabled",
                    "Filter": {"Prefix": "logs/"},
                    "Expiration": {"Days": 30}
                }
            ]
        }

        initial_obs_rules = [
            {
                "ID": "abort-incomplete-multipart",
                "Status": "Enabled",
                "Prefix": "",
                "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}
            }
        ]

        prev_client = self.s3_client
        fd, config_path = tempfile.mkstemp(prefix="test-huawei-obs-multipart-", suffix=".json")
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump(local_config, f)

            for mode in ("omit_filter", "base_prefix"):
                mock_obs = HuaweiOBSMockS3Client(initial_obs_rules, get_empty_mode=mode)
                self.s3_client = mock_obs

                # Run 1: must convert multipart V1 rule to V2 Filter, merge with local rules,
                # succeed on PUT, and PASS post-update verification even though GET omits Filter
                if not self.apply_lifecycle_management(f"huawei-obs-{mode}", config_path):
                    self.logger.error(f"Run 1 failed for Huawei OBS mode '{mode}'")
                    return False

                if mock_obs.put_count != 1:
                    self.logger.error(f"Mode '{mode}': expected 1 PUT on Run 1, got {mock_obs.put_count}")
                    return False

                put_by_id = {r['ID']: r for r in mock_obs.last_put_rules}
                if set(put_by_id.keys()) != {'temp-cleanup', 'logs-cleanup', 'abort-incomplete-multipart'}:
                    self.logger.error(f"Mode '{mode}': unexpected PUT rule IDs {set(put_by_id.keys())}")
                    return False

                mp_put = put_by_id['abort-incomplete-multipart']
                if 'Prefix' in mp_put or mp_put.get('Filter') != {'Prefix': ''}:
                    self.logger.error(f"Mode '{mode}': multipart rule PUT was not V2 Filter: {mp_put}")
                    return False

                # Confirm GET truly returned multipart rule without Filter
                get_after = mock_obs.get_bucket_lifecycle_configuration(f"huawei-obs-{mode}")['Rules']
                mp_get = next(r for r in get_after if r['ID'] == 'abort-incomplete-multipart')
                if 'Filter' in mp_get:
                    self.logger.error(f"Mode '{mode}': mock should have omitted Filter on GET")
                    return False

                # Run 2: must recognize semantic equality and skip redundant PUT (idempotent!)
                if not self.apply_lifecycle_management(f"huawei-obs-{mode}", config_path):
                    self.logger.error(f"Run 2 (idempotency) failed for Huawei OBS mode '{mode}'")
                    return False

                if mock_obs.put_count != 1:
                    self.logger.error(
                        f"Mode '{mode}': expected 1 PUT total after idempotent Run 2, got {mock_obs.put_count}"
                    )
                    return False

            self.logger.info(
                Colors.green("SUCCESS: Huawei OBS whole-bucket multipart rule verified and idempotent without Filter on GET")
            )
            return True
        finally:
            self.s3_client = prev_client
            if os.path.exists(config_path):
                os.remove(config_path)


def main():
    """Main function to handle command line arguments and execute actions."""
    parser = argparse.ArgumentParser(
        description='S3 Lifecycle Configuration Manager',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Apply lifecycle configuration to a bucket
  python3 s3_lifecycle_manager.py apply my-bucket /path/to/config.json

  # Apply with debug output
  python3 s3_lifecycle_manager.py apply my-bucket /path/to/config.json --debug

  # Run tests
  python3 s3_lifecycle_manager.py test

  # Run tests with debug output
  python3 s3_lifecycle_manager.py test --debug

Environment Variables:
  AWS_ACCESS_KEY_ID      - AWS access key ID (required)
  AWS_SECRET_ACCESS_KEY  - AWS secret access key (required)
  S3_ENDPOINT            - S3 endpoint URL (required)
  AWS_DEFAULT_REGION     - AWS region (optional)
  AWS_VERIFY_SSL         - Verify SSL certificates (default: false)
  S3_CA_BUNDLE          - Path to CA certificate bundle (optional)
  DEBUG                  - Enable debug mode (true/false, default: false)

Dependencies:
  pip install boto3
        """
    )

    parser.add_argument(
        '--debug',
        action='store_true',
        help='Enable debug mode with verbose output'
    )

    subparsers = parser.add_subparsers(dest='command', help='Available commands')

    # Apply command
    apply_parser = subparsers.add_parser('apply', help='Apply lifecycle configuration to S3 bucket')
    apply_parser.add_argument('bucket_name', help='S3 bucket name')
    apply_parser.add_argument('config_file', help='Path to lifecycle configuration JSON file')

    # Test command
    test_parser = subparsers.add_parser('test', help='Run functionality tests')

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    # Check for DEBUG environment variable if --debug flag is not set
    debug_mode = args.debug
    if not debug_mode:
        debug_env = os.getenv('DEBUG', 'false').lower()
        debug_mode = debug_env in ('true', '1', 'yes', 'on')
        if debug_mode:
            print("Debug mode enabled via DEBUG environment variable")

    try:
        if args.command == 'apply':
            # Create manager instance with AWS config
            manager = S3LifecycleManager(debug=debug_mode)
            success = manager.apply_lifecycle_management(args.bucket_name, args.config_file)
            sys.exit(0 if success else 1)

        elif args.command == 'test':
            # Create manager instance without AWS config for testing
            manager = S3LifecycleManager(debug=debug_mode, skip_aws_config=True)
            success = manager.run_tests()
            sys.exit(0 if success else 1)

    except KeyboardInterrupt:
        print("\nOperation cancelled by user")
        sys.exit(1)
    except Exception as e:
        print(f"Unexpected error: {e}")
        if debug_mode:
            import traceback
            traceback.print_exc()
        sys.exit(1)


if __name__ == '__main__':
    main()
