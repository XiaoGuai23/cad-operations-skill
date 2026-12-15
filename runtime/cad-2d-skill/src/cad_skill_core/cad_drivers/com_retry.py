"""Bounded retries at the COM dispatch boundary in a dedicated STA worker."""

# OLE calls RetryRejectedCall only when the server rejected the individual call
# before executing it. A later property failure must never replay AddLine, Add,
# or an entire stage which may already have changed the user's drawing.
_REGISTER_FILTER = """Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

[ComImport, Guid("00000016-0000-0000-C000-000000000046"),
 InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface ICadMessageFilter {
    [PreserveSig] int HandleInComingCall(int kind, IntPtr caller, int elapsed, IntPtr info);
    [PreserveSig] int RetryRejectedCall(IntPtr callee, int elapsed, int reason);
    [PreserveSig] int MessagePending(IntPtr callee, int elapsed, int pendingType);
}

public sealed class CadMessageFilter : ICadMessageFilter {
    [DllImport("ole32.dll")]
    private static extern int CoRegisterMessageFilter(ICadMessageFilter filter, out ICadMessageFilter old);
    private ICadMessageFilter previous;
    private static void CheckRegistration(int result) {
        if (result != 0) {
            throw new COMException("OLE message filter registration failed", result);
        }
    }
    public void Install() {
        CheckRegistration(CoRegisterMessageFilter(this, out previous));
    }
    public void Restore() {
        ICadMessageFilter removed;
        CheckRegistration(CoRegisterMessageFilter(previous, out removed));
    }
    public int HandleInComingCall(int kind, IntPtr caller, int elapsed, IntPtr info) { return 0; }
    public int RetryRejectedCall(IntPtr callee, int elapsed, int reason) {
        // SERVERCALL_REJECTED or SERVERCALL_RETRYLATER, at most four seconds per call.
        return (reason == 1 || reason == 2) && elapsed >= 0 && elapsed < 4000 ? 200 : -1;
    }
    public int MessagePending(IntPtr callee, int elapsed, int pendingType) { return 2; }
}
'@
$cadFilter = New-Object CadMessageFilter
$cadFilter.Install()
"""


def with_com_retry(script: str) -> str:
    """Run once in a fresh Windows PowerShell STA. Only OLE may resubmit rejected calls."""
    return (
        "$ErrorActionPreference = 'Stop'\n"
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
        + _REGISTER_FILTER
        + "try {\n" + script + "\n} finally {\n    $cadFilter.Restore()\n}\n"
    )
