"""Static and syntax checks for the one-time Windows read-only setup helper.

These tests only execute isolated certificate functions and never touch WinRM,
certificate stores, local accounts, firewall rules, or network settings.
"""

import os
from hashlib import sha256
import ssl
from tempfile import TemporaryDirectory

from board.edge.windows_pair import pair
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "tools" / "WindowsReadOnly.ps1"
PROBE_PATH = ROOT / "board" / "edge" / "windows_probe.py"
WMI_URI = "http://schemas.microsoft.com/wbem/wsman/1/wmi/root/cimv2/*"


class WindowsReadOnlyScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = SCRIPT_PATH.read_bytes()
        cls.text = cls.raw.decode("ascii")

    def test_script_is_ascii_and_documents_prerequisites(self):
        self.assertTrue(all(byte < 128 for byte in self.raw))
        self.assertTrue(self.text.startswith("<#"))
        for phrase in (
            "Windows PowerShell 5.1",
            "elevated administrator",
            "HTTPS listener on TCP 5986",
            "hostname and the selected IPv4 SAN",
            "dedicated non-administrator local WMI read-only user",
            "Windows Firewall",
            "never starts services",
            "changes firewall rules",
            "creates",
            "changes WMI namespace ACLs",
            "enables global WinRM certificate",
            "does not write passwords to project files",
        ):
            self.assertIn(phrase, self.text)

    def test_forbidden_configuration_and_network_commands_are_absent(self):
        forbidden = (
            r"\bStart-Service\b",
            r"\bSet-Service\b",
            r"\bNew-Service\b",
            r"\bRestart-Service\b",
            r"\bEnable-PSRemoting\b",
            r"\bSet-WSManQuickConfig\b",
            r"\bSet-Item\b",
            r"\bNew-WSManInstance\b",
            r"\bSet-WSManInstance\b",
            r"\bRemove-WSManInstance\b",
            r"\bNew-NetFirewallRule\b",
            r"\bSet-NetFirewallRule\b",
            r"\bnetsh\b",
            r"\bNew-LocalUser\b",
            r"\bSet-LocalUser\b",
            r"\bAdd-LocalGroupMember\b",
            r"\bnet\s+user\b",
            r"\bSet-Acl\b",
            r"\bSet-CimInstance\b",
            r"\bInvoke-CimMethod\b",
            r"\bInvoke-WebRequest\b",
            r"\bInvoke-RestMethod\b",
            r"\bNew-PSSession\b",
            r"\bEnter-PSSession\b",
            r"\bInvoke-Command\b",
            r"\bTest-WSMan\b",
            r"\bwinrs\b",
            r"\bwinrm\s+(?:quickconfig|set|create|delete)\b",
        )
        for pattern in forbidden:
            with self.subTest(pattern=pattern):
                self.assertIsNone(re.search(pattern, self.text, re.IGNORECASE))

        self.assertNotIn("ClientCertificate\\*", self.text)
        self.assertNotRegex(
            self.text,
            re.compile(r"New-Item[^\r\n]*Listener", re.IGNORECASE),
        )
        self.assertNotRegex(
            self.text,
            re.compile(r"Remove-Item[^\r\n]*Listener", re.IGNORECASE),
        )

    def test_service_and_global_auth_are_checked_not_changed(self):
        self.assertIn("Get-Service -Name WinRM", self.text)
        self.assertIn("$service.Status.ToString() -ne 'Running'", self.text)
        self.assertIn("This helper will not start services.", self.text)
        self.assertIn("Assert-GlobalCertificateAuthEnabled", self.text)
        self.assertIn(
            "WSMan:\\localhost\\Service\\Auth\\Certificate",
            self.text,
        )
        self.assertIn("This helper will not change global authentication.", self.text)

    def test_parameter_contract_and_interactive_credential_scope(self):
        self.assertRegex(
            self.text,
            r"ValidateSet\(\s*'Grant'\s*,\s*'Revoke'\s*\)",
        )
        for parameter in (
            "[string]$Action",
            "[string]$ClientCert",
            "[string]$Fingerprint",
            "[string]$UserName",
            "[string]$ServerCert",
        ):
            self.assertIn(parameter, self.text)

        for message in (
            "UserName is required for Grant.",
            "ServerCert is required for Grant.",
            "UserName is only valid for Grant.",
            "ServerCert is only valid for Grant.",
        ):
            self.assertIn(message, self.text)

        self.assertIn(
            "$credential = Get-Credential -UserName $localUserName",
            self.text,
        )
        self.assertIn("-Message", self.text)
        self.assertIn("Get-LocalUser -Name $LocalUserName", self.text)
        self.assertIn("Get-NormalizedCredentialUserName", self.text)
        self.assertIn(
            "Credential must be for the specified local account.",
            self.text,
        )

        for forbidden in (
            "ConvertTo-SecureString",
            "ConvertFrom-SecureString",
            "GetNetworkCredential",
            "Export-Clixml",
            ".Password",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.text)

        revoke_index = self.text.index("if ($Action -eq 'Revoke')")
        credential_index = self.text.index("$credential = Get-Credential")
        self.assertGreater(credential_index, revoke_index)

    def test_certificate_identity_and_purpose_validation(self):
        for phrase in (
            "^[0-9A-F]{64}$",
            "SHA256",
            "ComputeHash($certificate.RawData)",
            "Client certificate SHA256 fingerprint does not match -Fingerprint.",
            "^pinea-([0-9a-f]{16})$",
            "@localhost",
            "2.5.29.19",
            "2.5.29.37",
            "1.3.6.1.5.5.7.3.2",
            "CA:FALSE",
            "X509NameType]::UpnName",
            "$constraints.CertificateAuthority",
            "$ekuOids.Count -ne 1",
            "clientAuth",
            "BEGIN [A-Z ]*PRIVATE KEY",
            "must be self-signed",
            "16 KB limit",
        ):
            self.assertIn(phrase, self.text)

        self.assertIn("X509Certificate2", self.text)
        self.assertIn("X509NameType]::SimpleName", self.text)
        self.assertIn("SubjectName.RawData", self.text)
        self.assertIn("IssuerName.RawData", self.text)

    def test_exact_wmi_uri_and_mapping_scope(self):
        self.assertIn(
            "$script:WmiResourceUri = 'http://schemas.microsoft.com/wbem/wsman/1/wmi/root/cimv2/*'",
            self.text,
        )
        self.assertIn(WMI_URI, self.text)
        self.assertIn("WSMan:\\localhost\\ClientCertificate", self.text)
        self.assertIn("New-Item -Path $script:ClientCertificateRoot", self.text)
        self.assertIn("-Issuer $certInfo.Thumbprint", self.text)
        self.assertIn("-Subject $certInfo.Upn", self.text)
        self.assertIn("-URI $script:WmiResourceUri", self.text)
        self.assertIn("-Credential $credential", self.text)
        self.assertIn("-Name 'Issuer'", self.text)
        self.assertIn("-Name 'Subject'", self.text)
        self.assertIn("-Name 'Uri'", self.text)
        self.assertIn("-Name 'UserName'", self.text)
        self.assertIsNone(re.search(r"-URI\s+['\"]?\*", self.text))
        self.assertNotIn("URI=*", self.text)

        self.assertTrue(PROBE_PATH.exists())
        probe_text = PROBE_PATH.read_text("utf-8")
        self.assertIn(f'WMI_RESOURCE_URI = "{WMI_URI}"', probe_text)

    def test_local_account_and_administrator_rejection(self):
        for phrase in (
            "PSEdition -ne 'Desktop'",
            "WindowsBuiltInRole]::Administrator",
            "IsInRole",
            "Get-LocalUser -Name $LocalUserName",
            "Get-LocalGroupMember -SID $adminSid",
            "S-1-5-32-544",
            "-500$",
            "must not be a member of the local Administrators group",
            "must be a local account, not a domain account",
            "must be a local account name, not a UPN",
            "The dedicated local account is disabled.",
        ):
            self.assertIn(phrase, self.text)

    def test_trust_confirmation_store_handling_and_rollback(self):
        for phrase in (
            "Confirm-SelfSignedTrustRisk",
            "Read-Host",
            "Type TRUST to confirm these trust changes",
            "$answer -cne 'TRUST'",
            "Trust confirmation declined. No changes were made.",
            "LocalMachine\\Root",
            "LocalMachine\\TrustedPeople",
            "broader than one WMI mapping",
            "Test-CertificateInStore",
            "Add-CertificateToStore",
            "Remove-CertificateFromStore",
            "$addedRoot",
            "$addedTrustedPeople",
            "if ($missingStores.Count -gt 0)",
        ):
            self.assertIn(phrase, self.text)

        grant_start = self.text.index("Assert-GlobalCertificateAuthEnabled")
        confirm_index = self.text.index(
            "Confirm-SelfSignedTrustRisk -Stores", grant_start
        )
        add_index = self.text.index("Add-CertificateToStore -StoreName", grant_start)
        self.assertLess(confirm_index, add_index)

        rollback_start = self.text.index("} catch {", add_index)
        rollback = self.text[rollback_start:]
        self.assertIn("Remove-ExactMapping", rollback)
        self.assertIn("Remove-CertificateFromStore -StoreName 'TrustedPeople'", rollback)
        self.assertIn("Remove-CertificateFromStore -StoreName 'Root'", rollback)

    def test_server_certificate_export_and_failure_rollback(self):
        for phrase in (
            "5986",
            "HTTPS",
            "CertificateThumbprint",
            "Cert:\\LocalMachine\\My\\",
            "HasPrivateKey",
            "serverAuth",
            "-----BEGIN CERTIFICATE-----",
            "-----END CERTIFICATE-----",
            "Convert-CertificateToPem",
            "Write-NewPublicCertificate",
            "ServerCert must not overwrite ClientCert.",
            "The ServerCert parent directory must already exist.",
            "Existing files are never replaced.",
            "'CreateNew'",
        ):
            self.assertIn(phrase, self.text)
        self.assertNotIn("[System.IO.File]::Delete", self.text)

    @unittest.skipUnless(shutil.which("powershell.exe") and shutil.which("openssl"),
                         "Windows PowerShell and OpenSSL required")
    def test_board_certificate_accepted_only_with_matching_fingerprint(self):
        # Execute just the pure PEM validator, without loading the setup entry point.
        code = "$ErrorActionPreference='Stop'\n$Action='Grant'\n"
        code += self.text[self.text.index("$script:OidBasicConstraints"):self.text.index("function Get-ObjectPropertyText")]
        code += self.text[self.text.index("function Resolve-ExistingFilePath"):self.text.index("function Get-NormalizedLocalUserName")]
        code += """
        $valid = Read-ClientCertificate -Path $env:PUBLIC_PATH -ExpectedFingerprint $env:EXPECTED
        if ($valid.Upn -cne $env:EXPECTED_UPN) { throw 'UPN mismatch' }
        try {
            Read-ClientCertificate -Path $env:PUBLIC_PATH -ExpectedFingerprint ('0' * 64)
            throw 'mismatch was accepted'
        } catch {
            if ($_.Exception.Message -notlike '*fingerprint does not match*') { throw }
        }
        Write-Output 'PASS'
        """
        with TemporaryDirectory() as tmp:
            data = pair(Path(tmp), {"action": "prepare"})
            env = dict(os.environ,
                       EXPECTED=sha256(ssl.PEM_cert_to_DER_cert(data["cert"])).hexdigest(),
                       EXPECTED_UPN="pinea-" + data["token"] + "@localhost",
                       PUBLIC_PATH=str(Path(tmp) / "windows-pending" / data["token"] / "client.pem"))
            result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", code],
                                    env=env, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr[:500])
            self.assertEqual(result.stdout.strip(), b"PASS")

    def test_revoke_is_exact_and_does_not_remove_store_entries(self):
        revoke_start = self.text.index("if ($Action -eq 'Revoke')")
        grant_start = self.text.index("Assert-GlobalCertificateAuthEnabled", revoke_start)
        revoke_branch = self.text[revoke_start:grant_start]

        self.assertIn("Test-MappingMatches", revoke_branch)
        self.assertIn("-IssuerThumbprint $certInfo.Thumbprint", revoke_branch)
        self.assertIn("-SubjectUpn $certInfo.Upn", revoke_branch)
        self.assertIn("-Uri $script:WmiResourceUri", revoke_branch)
        self.assertIn("Remove-ExactMapping -Path $mapping.Path", revoke_branch)
        self.assertNotIn("-LocalUserName", revoke_branch)
        self.assertNotIn("Remove-CertificateFromStore", revoke_branch)
        self.assertIn(
            "Certificate store entries and unrelated mappings were not changed.",
            revoke_branch,
        )

        remove_section = self.text[
            self.text.index("function Remove-ExactMapping") : self.text.index(
                "function Test-CertificateInStore"
            )
        ]
        self.assertIn("Remove-Item -LiteralPath $mappingPath -Force -Recurse", remove_section)
        self.assertNotIn("*", remove_section)

    def test_windows_powershell_5_1_parser_syntax(self):
        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
        if not powershell:
            self.skipTest("Windows PowerShell parser is not available")

        parser_command = (
            "$tokens = $null; $errors = $null; "
            "[System.Management.Automation.Language.Parser]::ParseFile("
            "$env:SPIDERMAN_PS_SCRIPT, [ref]$tokens, [ref]$errors) | Out-Null; "
            "if ($errors.Count -gt 0) { "
            "$errors | ForEach-Object { "
            "Write-Error ('{0}:{1}: {2}' -f "
            "$_.Extent.StartLineNumber, $_.Extent.StartColumnNumber, $_.Message) }; "
            "exit 1 }; "
            "Write-Output ('PS_VERSION=' + $PSVersionTable.PSVersion.ToString()); "
            "Write-Output 'PARSE_OK'"
        )
        environment = os.environ.copy()
        environment["SPIDERMAN_PS_SCRIPT"] = str(SCRIPT_PATH)
        completed = subprocess.run(
            [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                parser_command,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            0,
            completed.returncode,
            f"PowerShell parse failed:\nSTDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}",
        )
        self.assertIn("PARSE_OK", completed.stdout)
        self.assertIn("PS_VERSION=5.1", completed.stdout)


if __name__ == "__main__":
    unittest.main()
