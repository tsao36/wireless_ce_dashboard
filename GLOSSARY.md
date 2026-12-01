# Wireless CE Issue Dashboard

This context tracks customer issues, their promotion into Jira, and turnaround across the support workflow.

## Language

**Promoted & Closed Customer Bug**:
A customer-found issue with a positive IPS case number, an IPS promotion status of Promoted or Done, and a computed closed status.
_Avoid_: Promoted bug, closed bug (when used without the full population criteria)

**Closed & Never Promoted IPS**:
A positive IPS case with a closed IPS status and a promotion status other than Promoted or Done.
_Avoid_: Closed unpromoted issue (when the IPS-only population is intended)

**CFE Turnaround Time (TAT)**:
The whole-day average of IPS-to-Jira, Jira sighting, and Jira pending hours; it excludes Jira open and in-progress hours.
_Avoid_: Total TAT (when referring specifically to the CFE measure)

**Fix Rate**:
The annual ratio of Jira records marked as software changes to the combined Jira, unpromoted IPS, and unpromoted HSD issue count; this is the dashboard's Driver Fixed Rate, not an Intel-specific fix rate.
_Avoid_: Intel software-fix rate (unless that separate metric is intended)

**Overview Issue Count**:
The number of distinct valid IPS case numbers created in a calendar year, including promoted and non-promoted cases; it is not the combined issue count used as the Fix Rate denominator.

**Triage Rate**:
The annual ratio of unique IPS cases with a promotion status of Promoted or Done to all unique IPS cases; this measures Jira promotion, not routing to R&D.
_Avoid_: R&D-routing rate (unless that separate metric is intended)

**CFE Team**:
The dashboard's team classification for an issue: WiFi CFE, BT CFE, CIE CFE, or Other.
_Avoid_: Team (when the CFE classification is intended)

**INF Category**:
An issue whose confirmed cause is a missing, incorrect, or defective driver INF file or its device-installation metadata.
_Avoid_: Driver issue (when no INF-file cause has been identified)

**Audio Category**:
A Bluetooth audio-path failure involving sound output, microphone, speaker, mute, or codec behavior.

**BIOS Category**:
An in-BIOS setup, firmware-table, or runtime BIOS-interface issue; POST and pre-boot issues are UEFI.

**Need-Triage Category**:
An issue with insufficient evidence for a wireless category, or one confirmed unrelated to Wi-Fi or Bluetooth.

**MSFT Category**:
An issue with evidence identifying a Microsoft-owned component or confirmed Microsoft root cause; a Windows version alone is insufficient.

**RF Category**:
A demonstrated radio or antenna fault, measured RF behavior, radio-regulatory limit, or RF certification request.

**Sensing Category**:
An explicit presence/proximity sensor, TAS, or sensing-measurement issue; Wi-Fi signal-strength fluctuation alone is not Sensing.