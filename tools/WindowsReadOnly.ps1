<#
.SYNOPSIS
    One-time Windows PowerShell 5.1 helper for PineaCAM read-only WMI access.

.DESCRIPTION
    Preconditions already configured by the computer owner:
    - Windows PowerShell 5.1 in an elevated administrator session.
    - WinRM service running with a trusted HTTPS listener on TCP 5986.
    - The HTTPS server certificate has a hostname and the selected IPv4 SAN.
    - A dedicated non-administrator local WMI read-only user exists.
    - Windows Firewall allows TCP 5986 only from the PineaCAM board source.

    Grant:
    - Verifies the PineaCAM self-signed public PEM certificate:
      CN=pinea-<16 lowercase hex>, SAN UPN=pinea-<same 16 hex>@localhost,
      BasicConstraints CA:FALSE, EKU clientAuth, and the SHA256 fingerprint.
    - Prompts locally for the dedicated user with Get-Credential.
    - Adds the exact certificate to LocalMachine\TrustedPeople and, only after
      explicit risk confirmation, LocalMachine\Root. A self-signed certificate
      in Root is machine-wide trust, which is broader than one WMI mapping.
    - Creates only the exact WSMan ClientCertificate mapping for the WMI URI
      http://schemas.microsoft.com/wbem/wsman/1/wmi/root/cimv2/*
      (must match board/edge/windows_probe.py).
    - Exports the existing HTTPS 5986 listener public certificate PEM.

    Revoke:
    - Removes only mappings whose Issuer (self-signed certificate SHA1
      thumbprint), Subject (SAN UPN), and URI exactly match this certificate
      and the root/cimv2 WMI URI.
    - Leaves certificate store entries and unrelated mappings unchanged.

    This helper never starts services, changes firewall rules, creates
    accounts, changes WMI namespace ACLs, enables global WinRM certificate
    authentication, changes listeners, or performs network operations. It
    does not write passwords to project files.
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Grant', 'Revoke')]
    [string]$Action,

    [Parameter(Mandatory = $true)]
    [string]$ClientCert,

    [Parameter(Mandatory = $true)]
    [string]$Fingerprint,

    [Parameter(Mandatory = $false)]
    [string]$UserName,

    [Parameter(Mandatory = $false)]
    [string]$ServerCert
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

$script:WmiResourceUri = 'http://schemas.microsoft.com/wbem/wsman/1/wmi/root/cimv2/*'
$script:ClientCertificateRoot = 'WSMan:\localhost\ClientCertificate'
$script:OidBasicConstraints = '2.5.29.19'
$script:OidExtendedKeyUsage = '2.5.29.37'
$script:OidClientAuth = '1.3.6.1.5.5.7.3.2'
$script:OidServerAuth = '1.3.6.1.5.5.7.3.1'
$script:AdministratorsSid = 'S-1-5-32-544'

function Get-ObjectPropertyText {
    param(
        $Object,
        [Parameter(Mandatory = $true)]
        [string]$Name
    )

    if ($null -eq $Object) {
        return ''
    }
    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property -or $null -eq $property.Value) {
        return ''
    }
    return [string]$property.Value
}

function Assert-WindowsPowerShell51Administrator {
    if ($PSVersionTable.PSEdition -ne 'Desktop' -or
        $PSVersionTable.PSVersion -lt [Version]'5.1') {
        throw 'Run this helper with Windows PowerShell 5.1.'
    }

    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object System.Security.Principal.WindowsPrincipal -ArgumentList $identity
    if (-not $principal.IsInRole(
            [System.Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run this helper from an elevated administrator session.'
    }
}

function Assert-WinRMServiceRunning {
    try {
        $service = Get-Service -Name WinRM -ErrorAction Stop
    } catch {
        throw 'The WinRM service is not installed or cannot be queried.'
    }
    if ($service.Status.ToString() -ne 'Running') {
        throw 'The WinRM service must already be running. This helper will not start services.'
    }
}

function Assert-GlobalCertificateAuthEnabled {
    $item = Get-Item -LiteralPath 'WSMan:\localhost\Service\Auth\Certificate' -ErrorAction Stop
    $value = Get-ObjectPropertyText -Object $item -Name 'Value'
    if ($value -ine 'true') {
        throw 'WinRM certificate authentication must already be enabled. This helper will not change global authentication.'
    }
}

function Resolve-ExistingFilePath {
    param(
        [string]$Path,
        [Parameter(Mandatory = $true)]
        [string]$ParameterName
    )

    if ([string]::IsNullOrWhiteSpace($Path)) {
        throw ("{0} is required." -f $ParameterName)
    }
    try {
        $fullPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
    } catch {
        throw ("{0} is not a valid file path." -f $ParameterName)
    }
    if (-not [System.IO.File]::Exists($fullPath)) {
        throw ("{0} does not exist: {1}" -f $ParameterName, $fullPath)
    }
    return $fullPath
}

function Get-ExtensionOids {
    param([System.Security.Cryptography.X509Certificates.X509Certificate2]$Certificate)
    $eku = $Certificate.Extensions[$script:OidExtendedKeyUsage]
    if ($null -eq $eku) { return }
    foreach ($usage in $eku.EnhancedKeyUsages) { $usage.Value }
}

function Read-ClientCertificate {
    param(
        [string]$Path,
        [string]$ExpectedFingerprint
    )

    $normalizedFingerprint = $ExpectedFingerprint.Trim().ToUpperInvariant()
    if ($normalizedFingerprint -cnotmatch '^[0-9A-F]{64}$') {
        throw 'Fingerprint must be exactly 64 hexadecimal characters.'
    }

    $fullPath = Resolve-ExistingFilePath -Path $Path -ParameterName 'ClientCert'
    $pemText = [System.IO.File]::ReadAllText($fullPath)
    if ($pemText -match '(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----') {
        throw 'ClientCert must contain only a public certificate PEM, not a private key.'
    }
    if ([regex]::Matches($pemText, '-----BEGIN CERTIFICATE-----').Count -ne 1 -or
        [regex]::Matches($pemText, '-----END CERTIFICATE-----').Count -ne 1) {
        throw 'ClientCert must contain exactly one PEM certificate.'
    }

    try {
        $certificate = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 `
            -ArgumentList $fullPath
    } catch {
        throw 'ClientCert is not a valid PEM X.509 certificate.'
    }

    if ($certificate.RawData.Length -gt 16384) {
        throw 'Client certificate exceeds the WinRM 16 KB limit.'
    }

    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
        $hashBytes = $sha256.ComputeHash($certificate.RawData)
    } finally {
        $sha256.Dispose()
    }
    $actualFingerprint = [BitConverter]::ToString($hashBytes).Replace('-', '').ToUpperInvariant()
    if ($actualFingerprint -cne $normalizedFingerprint) {
        throw 'Client certificate SHA256 fingerprint does not match -Fingerprint.'
    }

    $now = [DateTime]::UtcNow
    if ($Action -eq 'Grant' -and ($certificate.NotBefore.ToUniversalTime() -gt $now -or
        $certificate.NotAfter.ToUniversalTime() -lt $now)) {
        throw 'Client certificate is not currently valid.'
    }

    $subjectDer = [Convert]::ToBase64String($certificate.SubjectName.RawData)
    $issuerDer = [Convert]::ToBase64String($certificate.IssuerName.RawData)
    if ($subjectDer -cne $issuerDer) {
        throw 'ClientCert must be self-signed with matching subject and issuer.'
    }

    $simpleName = $certificate.GetNameInfo(
        [System.Security.Cryptography.X509Certificates.X509NameType]::SimpleName, $false)
    $cnMatch = [regex]::Match($simpleName, '^pinea-([0-9a-f]{16})$')
    if (-not $cnMatch.Success) {
        throw 'Client certificate CN must be pinea-<16 lowercase hex>.'
    }
    $expectedUpn = 'pinea-' + $cnMatch.Groups[1].Value + '@localhost'

    $constraints = $certificate.Extensions[$script:OidBasicConstraints]
    if ($null -eq $constraints -or $constraints.CertificateAuthority) {
        throw 'Client certificate must include BasicConstraints CA:FALSE.'
    }
    $ekuOids = @(Get-ExtensionOids -Certificate $certificate)
    if ($ekuOids.Count -ne 1 -or $ekuOids[0] -ne $script:OidClientAuth) {
        throw 'Client certificate must have only the clientAuth EKU.'
    }
    $upn = $certificate.GetNameInfo(
        [System.Security.Cryptography.X509Certificates.X509NameType]::UpnName, $false)
    if ($upn -cne $expectedUpn) {
        throw 'Client certificate SAN UPN does not match its CN.'
    }

    return [pscustomobject]@{
        Certificate = $certificate
        FullPath = $fullPath
        Cn = $simpleName
        Upn = $expectedUpn
        Sha256 = $actualFingerprint
        Thumbprint = $certificate.Thumbprint.ToUpperInvariant()
    }
}

function Get-NormalizedLocalUserName {
    param(
        [string]$Name
    )

    if ([string]::IsNullOrWhiteSpace($Name)) {
        throw 'UserName is required for Grant.'
    }
    $value = $Name.Trim()
    if ($value -match '@') {
        throw 'UserName must be a local account name, not a UPN.'
    }
    if ($value -match '^(?<domain>[^\\]+)\\(?<name>.+)$') {
        $domain = $Matches['domain']
        $value = $Matches['name']
        if ($domain -ne '.' -and $domain -ine $env:COMPUTERNAME) {
            throw 'UserName must be a local account, not a domain account.'
        }
    }
    if ($value -notmatch '^[A-Za-z0-9._-]{1,20}$') {
        throw 'UserName must be a simple local account name (1-20 ASCII characters).'
    }
    return $value
}

function Get-NormalizedCredentialUserName {
    param(
        [string]$Name
    )

    if ([string]::IsNullOrWhiteSpace($Name)) {
        return ''
    }
    $value = $Name.Trim()
    if ($value -match '^(?<domain>[^\\]+)\\(?<name>.+)$') {
        $domain = $Matches['domain']
        if ($domain -ne '.' -and $domain -ine $env:COMPUTERNAME) {
            throw 'Credential must be for the specified local account.'
        }
        $value = $Matches['name']
    }
    return $value
}

function Assert-LocalNonAdminUser {
    param(
        [string]$LocalUserName
    )

    try {
        $users = @(Get-LocalUser -Name $LocalUserName -ErrorAction Stop)
    } catch {
        throw ("UserName is not an existing local account: {0}" -f $LocalUserName)
    }
    if ($users.Count -ne 1) {
        throw ("UserName is not an existing local account: {0}" -f $LocalUserName)
    }
    $localUser = $users[0]
    if (-not $localUser.Enabled) {
        throw 'The dedicated local account is disabled.'
    }
    if ($localUser.SID.Value -match '-500$') {
        throw 'The built-in Administrator account cannot be used for certificate mapping.'
    }

    $adminSid = New-Object System.Security.Principal.SecurityIdentifier `
        -ArgumentList $script:AdministratorsSid
    # An unreadable membership list must never be treated as a negative result.
    $members = @(Get-LocalGroupMember -SID $adminSid -ErrorAction Stop)
    foreach ($member in $members) {
        if ($null -eq $member) {
            continue
        }
        if ($null -ne $member.SID -and $member.SID.Value -eq $localUser.SID.Value) {
            throw 'UserName must not be a member of the local Administrators group.'
        }
    }
    return $localUser
}

function Get-ClientCertificateMappings {
    $mappings = New-Object System.Collections.ArrayList
    foreach ($child in @(Get-ChildItem -LiteralPath $script:ClientCertificateRoot `
                -ErrorAction Stop)) {
        $path = Get-ObjectPropertyText -Object $child -Name 'PSPath'
        $values = @{}
        foreach ($entry in @(Get-ChildItem -LiteralPath $path -ErrorAction Stop)) {
            if ($entry.Name -in @('Issuer','Subject','Uri','UserName','Enabled')) {
                $values[$entry.Name] = [string]$entry.Value
            }
        }
        if (-not ($values.Issuer -and $values.Subject -and $values.Uri)) {
            throw 'Cannot inspect the existing WinRM certificate mappings.'
        }
        $item = [pscustomobject]$values
        [void]$mappings.Add([pscustomobject]@{
                Path = $path
                Issuer = Get-ObjectPropertyText -Object $item -Name 'Issuer'
                Subject = Get-ObjectPropertyText -Object $item -Name 'Subject'
                Uri = Get-ObjectPropertyText -Object $item -Name 'Uri'
                UserName = Get-ObjectPropertyText -Object $item -Name 'UserName'
                Enabled = Get-ObjectPropertyText -Object $item -Name 'Enabled'
            })
    }
    return $mappings.ToArray()
}

function Test-MappingMatches {
    param(
        $Mapping,
        [string]$IssuerThumbprint,
        [string]$SubjectUpn,
        [string]$Uri
    )

    return ($Mapping.Issuer -ieq $IssuerThumbprint -and
        $Mapping.Subject -ceq $SubjectUpn -and
        $Mapping.Uri -ieq $Uri)
}

function Test-MappingUserMatches {
    param(
        [string]$StoredUserName,
        [string]$LocalUserName
    )

    if ([string]::IsNullOrWhiteSpace($StoredUserName)) {
        return $false
    }
    $value = $StoredUserName.Trim()
    if ($value -match '^(?<domain>[^\\]+)\\(?<name>.+)$') {
        $domain = $Matches['domain']
        if ($domain -ne '.' -and $domain -ine $env:COMPUTERNAME) {
            return $false
        }
        $value = $Matches['name']
    }
    return ($value -ieq $LocalUserName)
}

function Get-NewExactMappingPaths {
    param(
        [string[]]$BeforePaths,
        [string]$IssuerThumbprint,
        [string]$SubjectUpn,
        [string]$Uri,
        [string]$LocalUserName
    )

    $paths = New-Object System.Collections.Generic.List[string]
    foreach ($mapping in @(Get-ClientCertificateMappings)) {
        if ($BeforePaths -contains $mapping.Path) {
            continue
        }
        if ((Test-MappingMatches -Mapping $mapping -IssuerThumbprint $IssuerThumbprint `
                    -SubjectUpn $SubjectUpn -Uri $Uri) -and
            (Test-MappingUserMatches -StoredUserName $mapping.UserName `
                    -LocalUserName $LocalUserName)) {
            [void]$paths.Add($mapping.Path)
        }
    }
    return $paths.ToArray()
}

function Remove-ExactMapping {
    param(
        [string]$Path,
        [string]$IssuerThumbprint,
        [string]$SubjectUpn,
        [string]$Uri,
        [string]$LocalUserName = ''
    )

    $live = @(Get-ClientCertificateMappings | Where-Object {
            $_.Path -ieq $Path -and
            (Test-MappingMatches -Mapping $_ -IssuerThumbprint $IssuerThumbprint `
                -SubjectUpn $SubjectUpn -Uri $Uri) -and
            ([string]::IsNullOrEmpty($LocalUserName) -or
                (Test-MappingUserMatches -StoredUserName $_.UserName `
                    -LocalUserName $LocalUserName))
        })
    if ($live.Count -eq 0) {
        return $false
    }
    if ($live.Count -ne 1) {
        throw 'Refusing to remove an ambiguous certificate mapping.'
    }
    $mappingPath = $live[0].Path
    Remove-Item -LiteralPath $mappingPath -Force -Recurse -ErrorAction Stop
    return $true
}

function Test-CertificateInStore {
    param(
        [string]$StoreName,
        [string]$Thumbprint
    )

    $store = New-Object System.Security.Cryptography.X509Certificates.X509Store `
        -ArgumentList @($StoreName,
            [System.Security.Cryptography.X509Certificates.StoreLocation]::LocalMachine)
    try {
        $store.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadOnly)
        foreach ($certificate in $store.Certificates) {
            if ($certificate.Thumbprint -ieq $Thumbprint) {
                return $true
            }
        }
        return $false
    } finally {
        $store.Close()
    }
}

function Add-CertificateToStore {
    param(
        [string]$StoreName,
        [System.Security.Cryptography.X509Certificates.X509Certificate2]$Certificate
    )

    $store = New-Object System.Security.Cryptography.X509Certificates.X509Store `
        -ArgumentList @($StoreName,
            [System.Security.Cryptography.X509Certificates.StoreLocation]::LocalMachine)
    try {
        $store.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadWrite)
        $store.Add($Certificate)
    } finally {
        $store.Close()
    }
}

function Remove-CertificateFromStore {
    param(
        [string]$StoreName,
        [string]$Thumbprint
    )

    $store = New-Object System.Security.Cryptography.X509Certificates.X509Store `
        -ArgumentList @($StoreName,
            [System.Security.Cryptography.X509Certificates.StoreLocation]::LocalMachine)
    try {
        $store.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadWrite)
        $matches = New-Object System.Collections.ArrayList
        foreach ($certificate in $store.Certificates) {
            if ($certificate.Thumbprint -ieq $Thumbprint) {
                [void]$matches.Add($certificate)
            }
        }
        foreach ($certificate in $matches) {
            $store.Remove($certificate)
        }
    } finally {
        $store.Close()
    }
}

function Confirm-SelfSignedTrustRisk {
    param(
        [string[]]$Stores,
        [string]$Upn,
        [string]$Sha256,
        [string]$Thumbprint
    )

    $storeText = $Stores -join ', '
    Write-Host ''
    Write-Host 'Trust confirmation required.'
    Write-Host ("The self-signed PineaCAM client certificate will be added to: {0}" -f $storeText)
    Write-Host 'LocalMachine\Root is machine-wide trust for this exact certificate and is broader than one WMI mapping.'
    Write-Host 'LocalMachine\TrustedPeople trusts this certificate for WinRM client authentication.'
    Write-Host ("Subject UPN: {0}" -f $Upn)
    Write-Host ("SHA256: {0}" -f $Sha256)
    Write-Host ("Issuer SHA1 thumbprint: {0}" -f $Thumbprint)
    $answer = Read-Host 'Type TRUST to confirm these trust changes, or press Enter to cancel'
    if ($answer -cne 'TRUST') {
        throw 'Trust confirmation declined. No changes were made.'
    }
}

function Get-ExistingServerCertificate {
    $listenerRoot = 'WSMan:\localhost\Listener'
    $found = New-Object System.Collections.ArrayList
    foreach ($listener in @(Get-ChildItem -LiteralPath $listenerRoot -ErrorAction Stop)) {
        $details = @{}
        foreach ($detail in @(Get-ChildItem -Path $listener.PSPath -ErrorAction Stop)) {
            $name = Get-ObjectPropertyText -Object $detail -Name 'Name'
            $value = Get-ObjectPropertyText -Object $detail -Name 'Value'
            if (-not [string]::IsNullOrWhiteSpace($name)) {
                $details[$name] = $value
            }
        }

        $transport = ''
        if ($details.ContainsKey('Transport')) {
            $transport = $details['Transport']
        }
        $portText = ''
        if ($details.ContainsKey('Port')) {
            $portText = $details['Port']
        }
        if ($transport -ine 'HTTPS' -or $portText -notmatch '^\d+$' -or [int]$portText -ne 5986) {
            continue
        }

        $enabled = ''
        if ($details.ContainsKey('Enabled')) {
            $enabled = $details['Enabled']
        }
        if (-not [string]::IsNullOrWhiteSpace($enabled) -and $enabled -ine 'true') {
            continue
        }

        $thumbprint = ''
        if ($details.ContainsKey('CertificateThumbprint')) {
            $thumbprint = ($details['CertificateThumbprint'] -replace '\s', '').ToUpperInvariant()
        }
        if ([string]::IsNullOrWhiteSpace($thumbprint)) {
            continue
        }
        $address = ''
        if ($details.ContainsKey('Address')) {
            $address = $details['Address']
        }
        [void]$found.Add([pscustomobject]@{
                Thumbprint = $thumbprint
                Address = $address
            })
    }

    if ($found.Count -eq 0) {
        throw 'No existing WinRM HTTPS listener on port 5986 was found. Configure it before running this helper.'
    }
    $uniqueThumbprints = @($found | ForEach-Object { $_.Thumbprint } | Sort-Object -Unique)
    if ($uniqueThumbprints.Count -ne 1) {
        throw 'Multiple WinRM HTTPS 5986 listeners use different certificates. Resolve that prerequisite first.'
    }

    $serverThumbprint = $uniqueThumbprints[0]
    try {
        $serverCertificate = Get-Item -LiteralPath ('Cert:\LocalMachine\My\' + $serverThumbprint) `
            -ErrorAction Stop
    } catch {
        throw 'The HTTPS listener certificate was not found in LocalMachine\My.'
    }
    if (-not $serverCertificate.HasPrivateKey) {
        throw 'The HTTPS listener certificate has no private key in LocalMachine\My.'
    }
    if (@(Get-ExtensionOids -Certificate $serverCertificate) -notcontains $script:OidServerAuth) {
        throw 'The HTTPS listener certificate does not include serverAuth EKU.'
    }
    $now = [DateTime]::UtcNow
    if ($serverCertificate.NotBefore.ToUniversalTime() -gt $now -or
        $serverCertificate.NotAfter.ToUniversalTime() -lt $now) {
        throw 'The HTTPS listener certificate is not currently valid.'
    }
    return $serverCertificate
}

function Convert-CertificateToPem {
    param(
        [System.Security.Cryptography.X509Certificates.X509Certificate2]$Certificate
    )

    $base64 = [Convert]::ToBase64String(
        $Certificate.RawData, [Base64FormattingOptions]::InsertLineBreaks)
    return "-----BEGIN CERTIFICATE-----`r`n$base64`r`n-----END CERTIFICATE-----`r`n"
}

function Resolve-ServerCertificatePath {
    param(
        [string]$Path,
        [string]$ClientCertFullPath
    )

    if ([string]::IsNullOrWhiteSpace($Path)) {
        throw 'ServerCert is required for Grant.'
    }
    try {
        $fullPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
    } catch {
        throw 'ServerCert is not a valid file path.'
    }
    if ($fullPath -ieq $ClientCertFullPath) {
        throw 'ServerCert must not overwrite ClientCert.'
    }
    if ([System.IO.Directory]::Exists($fullPath)) {
        throw 'ServerCert must be a file path, not a directory.'
    }
    $parent = [System.IO.Path]::GetDirectoryName($fullPath)
    if ([string]::IsNullOrWhiteSpace($parent) -or -not [System.IO.Directory]::Exists($parent)) {
        throw 'The ServerCert parent directory must already exist.'
    }
    return $fullPath
}

function Write-NewPublicCertificate {
    param([string]$Path, [byte[]]$Bytes)
    $stream = [System.IO.File]::Open($Path, 'CreateNew', 'Write', 'None')
    try { $stream.Write($Bytes, 0, $Bytes.Length) }
    finally { $stream.Dispose() }
}

if ($Action -eq 'Grant') {
    if ([string]::IsNullOrWhiteSpace($UserName)) {
        throw 'UserName is required for Grant.'
    }
    if ([string]::IsNullOrWhiteSpace($ServerCert)) {
        throw 'ServerCert is required for Grant.'
    }
} else {
    if (-not [string]::IsNullOrWhiteSpace($UserName)) {
        throw 'UserName is only valid for Grant.'
    }
    if (-not [string]::IsNullOrWhiteSpace($ServerCert)) {
        throw 'ServerCert is only valid for Grant.'
    }
}

Assert-WindowsPowerShell51Administrator
Assert-WinRMServiceRunning
$certInfo = Read-ClientCertificate -Path $ClientCert -ExpectedFingerprint $Fingerprint

if ($Action -eq 'Revoke') {
    $exactMappings = @(Get-ClientCertificateMappings | Where-Object {
            Test-MappingMatches -Mapping $_ -IssuerThumbprint $certInfo.Thumbprint `
                -SubjectUpn $certInfo.Upn -Uri $script:WmiResourceUri
        })
    if ($exactMappings.Count -eq 0) {
        Write-Host 'No exact certificate mapping found; nothing changed.'
        return
    }

    $removed = 0
    foreach ($mapping in $exactMappings) {
        if (Remove-ExactMapping -Path $mapping.Path -IssuerThumbprint $certInfo.Thumbprint `
                -SubjectUpn $certInfo.Upn -Uri $script:WmiResourceUri) {
            $removed++
        }
    }
    Write-Host ("Revoked {0} exact mapping(s) for SHA256 {1} and URI {2}." -f `
            $removed, $certInfo.Sha256, $script:WmiResourceUri)
    Write-Host 'Certificate store entries and unrelated mappings were not changed.'
    return
}

Assert-GlobalCertificateAuthEnabled
$localUserName = Get-NormalizedLocalUserName -Name $UserName
$localUser = Assert-LocalNonAdminUser -LocalUserName $localUserName
$serverCertificate = Get-ExistingServerCertificate
$serverCertFullPath = Resolve-ServerCertificatePath -Path $ServerCert `
    -ClientCertFullPath $certInfo.FullPath

if ([System.IO.File]::Exists($serverCertFullPath)) {
    throw 'Choose a new ServerCert path. Existing files are never replaced.'
}
$serverPemBytes = [System.Text.Encoding]::ASCII.GetBytes(
    (Convert-CertificateToPem -Certificate $serverCertificate))

$allMappings = @(Get-ClientCertificateMappings)
$exactMappings = @($allMappings | Where-Object {
        Test-MappingMatches -Mapping $_ -IssuerThumbprint $certInfo.Thumbprint `
            -SubjectUpn $certInfo.Upn -Uri $script:WmiResourceUri
    })
if ($exactMappings.Count -gt 1) {
    throw 'Multiple exact certificate mappings exist. Run Revoke before Grant.'
}

$needMapping = $true
if ($exactMappings.Count -eq 1) {
    if (-not (Test-MappingUserMatches -StoredUserName $exactMappings[0].UserName `
                -LocalUserName $localUserName)) {
        throw 'An exact certificate mapping already exists for a different user. Run Revoke first.'
    }
    if (-not [string]::IsNullOrWhiteSpace($exactMappings[0].Enabled) -and
        $exactMappings[0].Enabled -ine 'true') {
        throw 'An exact certificate mapping already exists but is disabled. Run Revoke first.'
    }
    $needMapping = $false
}

$relatedMappings = @($allMappings | Where-Object {
        $_.Issuer -ieq $certInfo.Thumbprint -and
        $_.Subject -ceq $certInfo.Upn -and
        $_.Uri -ine $script:WmiResourceUri
    })
if ($relatedMappings.Count -gt 0) {
    throw 'Other mappings exist for this identity. Review them before granting access.'
}

$hasTrustedPeople = Test-CertificateInStore -StoreName 'TrustedPeople' `
    -Thumbprint $certInfo.Thumbprint
$hasRoot = Test-CertificateInStore -StoreName 'Root' -Thumbprint $certInfo.Thumbprint
$missingStores = New-Object System.Collections.Generic.List[string]
if (-not $hasRoot) {
    [void]$missingStores.Add('LocalMachine\Root')
}
if (-not $hasTrustedPeople) {
    [void]$missingStores.Add('LocalMachine\TrustedPeople')
}
if ($missingStores.Count -gt 0) {
    Confirm-SelfSignedTrustRisk -Stores $missingStores.ToArray() -Upn $certInfo.Upn `
        -Sha256 $certInfo.Sha256 -Thumbprint $certInfo.Thumbprint
}

$credential = $null
if ($needMapping) {
    $credential = Get-Credential -UserName $localUserName `
        -Message ("Enter the password for local WMI read-only user {0}. It is not written to project files." -f $localUserName)
    if ($null -eq $credential) {
        throw 'Credential prompt was cancelled. No changes were made.'
    }
    $credentialUserName = Get-NormalizedCredentialUserName -Name $credential.UserName
    if ($credentialUserName -ine $localUserName) {
        throw 'Credential must be for the specified local account.'
    }
}

$beforeMappingPaths = @($allMappings | ForEach-Object { $_.Path })
$addedRoot = $false
$addedTrustedPeople = $false
$attemptedMappingCreation = $false
$createdMappingPaths = @()

try {
    if (-not $hasRoot) {
        Add-CertificateToStore -StoreName 'Root' -Certificate $certInfo.Certificate
        $addedRoot = $true
    }
    if (-not $hasTrustedPeople) {
        Add-CertificateToStore -StoreName 'TrustedPeople' -Certificate $certInfo.Certificate
        $addedTrustedPeople = $true
    }

    if ($needMapping) {
        $attemptedMappingCreation = $true
        $null = New-Item -Path $script:ClientCertificateRoot `
            -Issuer $certInfo.Thumbprint -Subject $certInfo.Upn `
            -URI $script:WmiResourceUri -Credential $credential -Force -ErrorAction Stop
        $createdMappingPaths = @(Get-NewExactMappingPaths -BeforePaths $beforeMappingPaths `
                -IssuerThumbprint $certInfo.Thumbprint -SubjectUpn $certInfo.Upn `
                -Uri $script:WmiResourceUri -LocalUserName $localUserName)
        if ($createdMappingPaths.Count -ne 1) {
            throw 'Failed to verify exactly one new certificate mapping.'
        }
    }

    $verifiedMappings = @(Get-ClientCertificateMappings | Where-Object {
            (Test-MappingMatches -Mapping $_ -IssuerThumbprint $certInfo.Thumbprint `
                -SubjectUpn $certInfo.Upn -Uri $script:WmiResourceUri) -and
            (Test-MappingUserMatches -StoredUserName $_.UserName `
                -LocalUserName $localUserName)
        })
    if ($verifiedMappings.Count -ne 1) {
        throw 'Certificate mapping verification failed.'
    }

    Write-NewPublicCertificate -Path $serverCertFullPath -Bytes $serverPemBytes
    Write-Host 'Grant complete.'
    Write-Host ("Client certificate SHA256: {0}" -f $certInfo.Sha256)
    Write-Host ("Mapped local user: {0}" -f $localUserName)
    Write-Host ("Mapping subject UPN: {0}" -f $certInfo.Upn)
    Write-Host ("Mapping URI: {0}" -f $script:WmiResourceUri)
    Write-Host ("Exported server certificate: {0}" -f $serverCertFullPath)
} catch {
    $grantError = $_
    $rollbackErrors = New-Object System.Collections.Generic.List[string]

    if ($attemptedMappingCreation -and $createdMappingPaths.Count -eq 0) {
        try {
            $createdMappingPaths = @(Get-NewExactMappingPaths -BeforePaths $beforeMappingPaths `
                    -IssuerThumbprint $certInfo.Thumbprint -SubjectUpn $certInfo.Upn `
                    -Uri $script:WmiResourceUri -LocalUserName $localUserName)
        } catch {
            [void]$rollbackErrors.Add(
                'Could not re-check the new mapping during rollback: ' + $_.Exception.Message)
        }
    }

    foreach ($mappingPath in @($createdMappingPaths)) {
        try {
            $null = Remove-ExactMapping -Path $mappingPath `
                -IssuerThumbprint $certInfo.Thumbprint -SubjectUpn $certInfo.Upn `
                -Uri $script:WmiResourceUri -LocalUserName $localUserName
        } catch {
            [void]$rollbackErrors.Add('Mapping rollback failed: ' + $_.Exception.Message)
        }
    }

    if ($addedTrustedPeople) {
        try {
            Remove-CertificateFromStore -StoreName 'TrustedPeople' -Thumbprint $certInfo.Thumbprint
        } catch {
            [void]$rollbackErrors.Add(
                'TrustedPeople rollback failed: ' + $_.Exception.Message)
        }
    }
    if ($addedRoot) {
        try {
            Remove-CertificateFromStore -StoreName 'Root' -Thumbprint $certInfo.Thumbprint
        } catch {
            [void]$rollbackErrors.Add('Root rollback failed: ' + $_.Exception.Message)
        }
    }

    if ($rollbackErrors.Count -gt 0) {
        throw ("Grant failed: {0}. Rollback issues: {1}" -f `
                $grantError.Exception.Message, ($rollbackErrors -join '; '))
    }
    Write-Warning ("Grant failed; changes made by this run were rolled back. Cause: {0}" -f `
            $grantError.Exception.Message)
    throw
}
