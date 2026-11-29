<#
  Burns discs with the Windows built-in IMAPI2 service. Called by burner.py; prints one JSON object per line.

  -Action list                                          list burner drives
  -Action media -Drive <id>                             report the disc in the drive (type, blank, free space)
  -Action burn  -Drive <id> -Manifest <tsv> -IndexDir <dir> -Label <name>
  -Action iso   -Manifest <tsv> -IndexDir <dir> -Label <name> -Out <file.iso>
  -Action eject -Drive <id>                             eject, then try to close the tray

  The manifest has one line per file: <path on disc>\t<source file path>
#>
param(
    [Parameter(Mandatory = $true)][ValidateSet('list', 'media', 'burn', 'iso', 'eject')][string]$Action,
    [string]$Drive,
    [string]$Manifest,
    [string]$IndexDir,
    [string]$Label,
    [string]$Out
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false

function Emit($obj) {
    [Console]::Out.WriteLine(($obj | ConvertTo-Json -Compress))
    [Console]::Out.Flush()
}

Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;

// Read-only COM IStream over a file that holds a handle only while IMAPI is reading it. A disc can hold
// tens of thousands of files, and keeping all of them open at once fails on many network shares (NAS).
// Size and timestamps are read once up front so Stat never touches the network, and are kept in range.
public class LazyFileStream : IStream {
    readonly string path;
    readonly string name;     // path on the disc, shown in progress messages
    readonly long length;
    readonly System.Runtime.InteropServices.ComTypes.FILETIME ctime, mtime, atime;
    long pos;
    FileStream fs;

    public long Length { get { return length; } }

    public LazyFileStream(string path, string name) {
        this.path = path;
        this.name = name;
        FileInfo fi = new FileInfo(path);
        if (!fi.Exists) throw new FileNotFoundException("File not found", path);
        length = fi.Length;
        DateTime m = Sane(fi.LastWriteTimeUtc, DateTime.UtcNow);
        mtime = ToFileTime(m);
        ctime = ToFileTime(Sane(fi.CreationTimeUtc, m));
        atime = ToFileTime(Sane(fi.LastAccessTimeUtc, m));
        using (Open()) { }   // fail now, not halfway through a burn, if the file can't be read
    }

    LazyFileStream(LazyFileStream o) {
        path = o.path; name = o.name; length = o.length; ctime = o.ctime; mtime = o.mtime; atime = o.atime; pos = o.pos;
    }

    static DateTime Sane(DateTime t, DateTime fallback) {
        return t.Year >= 1980 && t.Year < 2100 ? t : fallback;
    }

    static System.Runtime.InteropServices.ComTypes.FILETIME ToFileTime(DateTime t) {
        long v = t.ToFileTimeUtc();
        System.Runtime.InteropServices.ComTypes.FILETIME f;
        f.dwLowDateTime = (int)(v & 0xFFFFFFFF);
        f.dwHighDateTime = (int)(v >> 32);
        return f;
    }

    FileStream Open() {
        return new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete,
                              1 << 20, FileOptions.SequentialScan);
    }

    void Close() {
        if (fs != null) { fs.Dispose(); fs = null; }
    }

    public void Read(byte[] pv, int cb, IntPtr pcbRead) {
        int total = 0;
        if (pos < length && cb > 0) {
            if (fs == null) fs = Open();
            if (fs.Position != pos) fs.Position = pos;
            while (total < cb) {
                int n = fs.Read(pv, total, cb - total);
                if (n <= 0) break;
                total += n;
            }
            pos += total;
            MDiscIO.Progress(name, length, total);
        }
        if (pos >= length || total < cb) Close();
        if (pcbRead != IntPtr.Zero) Marshal.WriteInt32(pcbRead, total);
    }

    public void Seek(long dlibMove, int dwOrigin, IntPtr plibNewPosition) {
        long p = dwOrigin == 0 ? dlibMove : dwOrigin == 1 ? pos + dlibMove : length + dlibMove;
        if (p < 0) throw new COMException("Seek before start of file", unchecked((int)0x80030019));  // STG_E_SEEKERROR
        pos = p;
        if (plibNewPosition != IntPtr.Zero) Marshal.WriteInt64(plibNewPosition, pos);
    }

    public void Stat(out System.Runtime.InteropServices.ComTypes.STATSTG s, int grfStatFlag) {
        s = new System.Runtime.InteropServices.ComTypes.STATSTG();
        s.type = 2;   // STGTY_STREAM
        s.cbSize = length;
        s.mtime = mtime; s.ctime = ctime; s.atime = atime;
        s.pwcsName = (grfStatFlag & 1) != 0 ? null : Path.GetFileName(path);   // 1 = STATFLAG_NONAME
    }

    public void Clone(out IStream ppstm) { ppstm = new LazyFileStream(this); }

    public void CopyTo(IStream pstm, long cb, IntPtr pcbRead, IntPtr pcbWritten) {
        byte[] buf = new byte[1 << 20];
        long done = 0;
        IntPtr pn = Marshal.AllocHGlobal(sizeof(int));
        try {
            while (done < cb) {
                Read(buf, (int)Math.Min(buf.Length, cb - done), pn);
                int n = Marshal.ReadInt32(pn);
                if (n <= 0) break;
                pstm.Write(buf, n, IntPtr.Zero);
                done += n;
            }
        } finally {
            Marshal.FreeHGlobal(pn);
        }
        if (pcbRead != IntPtr.Zero) Marshal.WriteInt64(pcbRead, done);
        if (pcbWritten != IntPtr.Zero) Marshal.WriteInt64(pcbWritten, done);
    }

    public void Commit(int grfCommitFlags) { }
    public void Revert() { }
    public void Write(byte[] pv, int cb, IntPtr pcbWritten) { throw new COMException("Read-only", unchecked((int)0x80030005)); }
    public void SetSize(long libNewSize) { throw new COMException("Read-only", unchecked((int)0x80030005)); }
    public void LockRegion(long libOffset, long cb, int dwLockType) { throw new COMException("Not supported", unchecked((int)0x80030001)); }
    public void UnlockRegion(long libOffset, long cb, int dwLockType) { throw new COMException("Not supported", unchecked((int)0x80030001)); }
}

public static class MDiscIO {
    // Opens a file as a COM IStream without reading it into memory. Long paths get the \\?\ prefix.
    public static object OpenRead(string path, string name) {
        if (path.Length >= 248 && !path.StartsWith(@"\\?\")) {
            path = path.StartsWith(@"\\") ? @"\\?\UNC\" + path.Substring(2) : @"\\?\" + path;
        }
        return new LazyFileStream(path, name);
    }

    // Write progress. While a disc is written, IMAPI pulls each file's bytes through LazyFileStream, so the
    // bytes read are the bytes going to the disc (give or take IMAPI's small buffer). IMAPI reads small
    // files into memory earlier, while the image is built; StartReporting leaves those out of the total.
    public static long Total;       // bytes in all the files of the manifest
    static bool reporting;
    static long done, lastWriteMs, lastFileMs = -100000;
    static string lastFile;
    static bool finished;
    static readonly object gate = new object();
    static readonly System.Diagnostics.Stopwatch clock = System.Diagnostics.Stopwatch.StartNew();

    public static void StartReporting() {
        lock (gate) {
            Total -= done;
            done = 0;
            reporting = true;
        }
    }

    public static void Progress(string name, long size, int n) {
        lock (gate) {
            done += n;
            if (!reporting) return;
            long ms = clock.ElapsedMilliseconds;
            // Name each file as it starts. Small files come thick and fast, so those are listed at most
            // once a second; anything over 50 MB is always listed.
            if (name != lastFile) {
                lastFile = name;
                if (size >= 50 * 1024 * 1024 || ms - lastFileMs >= 1000) {
                    lastFileMs = ms;
                    Console.Out.WriteLine("{\"type\":\"file\",\"file\":" + Json(name) + ",\"size\":" + size + "}");
                }
            }
            bool end = done >= Total;
            if ((end && !finished) || (!end && ms - lastWriteMs >= 500)) {
                lastWriteMs = ms;
                finished = end;
                Console.Out.WriteLine("{\"type\":\"write\",\"done\":" + Math.Min(done, Total) + ",\"total\":" + Total
                                      + ",\"file\":" + Json(name) + "}");
            }
            Console.Out.Flush();
        }
    }

    static string Json(string s) {
        System.Text.StringBuilder b = new System.Text.StringBuilder("\"");
        foreach (char c in s) {
            if (c == '"' || c == '\\') b.Append('\\').Append(c);
            else if (c < ' ') b.AppendFormat("\\u{0:x4}", (int)c);
            else b.Append(c);
        }
        return b.Append('"').ToString();
    }

    // Copies an IMAPI image stream to a file, printing progress as JSON lines.
    public static void SaveStream(object comStream, string path) {
        IStream s = (IStream)comStream;
        System.Runtime.InteropServices.ComTypes.STATSTG st;
        s.Stat(out st, 1);
        long total = st.cbSize, done = 0;
        int lastPct = -1;
        byte[] buf = new byte[4 * 1024 * 1024];
        IntPtr pRead = Marshal.AllocHGlobal(sizeof(int));
        try {
            using (FileStream fs = File.Create(path)) {
                while (true) {
                    s.Read(buf, buf.Length, pRead);
                    int n = Marshal.ReadInt32(pRead);
                    if (n <= 0) break;
                    fs.Write(buf, 0, n);
                    done += n;
                    int pct = total > 0 ? (int)(done * 100 / total) : 0;
                    if (pct != lastPct) {
                        lastPct = pct;
                        Console.Out.WriteLine("{\"type\":\"progress\",\"pct\":" + pct + "}");
                        Console.Out.Flush();
                    }
                }
            }
        } finally {
            Marshal.FreeHGlobal(pRead);
        }
    }
}
'@

function Get-Recorder($id) {
    $r = New-Object -ComObject IMAPI2.MsftDiscRecorder2
    $r.InitializeDiscRecorder($id)
    return $r
}

function Describe-Error($err) {
    # The innermost exception's message, plus its HRESULT so IMAPI errors can be looked up.
    $e = $err.Exception
    while ($e.InnerException) { $e = $e.InnerException }
    return ("{0} (error 0x{1:X8})" -f $e.Message.Trim(), $e.HResult)
}

function Describe-File($path) {
    try {
        $f = Get-Item -LiteralPath $path -Force
        return ("File details: {0:N0} bytes, attributes {1}, modified {2:u}, created {3:u}" -f
                $f.Length, $f.Attributes, $f.LastWriteTimeUtc, $f.CreationTimeUtc)
    } catch {
        return ''
    }
}

function Get-MediaInfo($id) {
    # Reports the disc in the drive: whether it can be written, whether it's blank, and its free space.
    $recorder = Get-Recorder $id
    $fmt = New-Object -ComObject IMAPI2.MsftDiscFormat2Data
    $info = @{ type = 'media'; writable = $false; blank = $false; media_type = 0; free_bytes = 0; total_bytes = 0 }
    if (-not $fmt.IsRecorderSupported($recorder)) { return $info }
    try { $present = $fmt.IsCurrentMediaSupported($recorder) } catch { $present = $false }
    if (-not $present) { return $info }
    $fmt.Recorder = $recorder
    $fmt.ClientName = 'MDiscArchiver'
    $info.writable = $true
    $info.media_type = [int]$fmt.CurrentPhysicalMediaType
    $info.blank = [bool]$fmt.MediaHeuristicallyBlank
    $info.free_bytes = [long]$fmt.FreeSectorsOnMedia * 2048
    $info.total_bytes = [long]$fmt.TotalSectorsOnMedia * 2048
    return $info
}

function New-Image($recorder) {
    $fs = New-Object -ComObject IMAPI2FS.MsftFileSystemImage
    if ($recorder) { $fs.ChooseImageDefaults($recorder) } else { $fs.FreeMediaBlocks = 0 }  # 0 = no size limit
    $fs.FileSystemsToCreate = 4   # UDF only (handles files over 4 GB and long names)
    try { $fs.UDFRevision = 0x250 } catch { Emit @{ type = 'log'; msg = 'UDF 2.50 not available; using default UDF revision' } }
    $fs.VolumeName = $Label

    $root = $fs.Root
    $root.AddTree($IndexDir, $true)    # adds the _index folder
    $made = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    $lines = [IO.File]::ReadAllLines($Manifest, [Text.Encoding]::UTF8)
    $total = $lines.Count
    $i = 0
    foreach ($line in $lines) {
        if (-not $line) { continue }
        $parts = $line.Split("`t")
        $dest = $parts[0]; $src = $parts[1]

        # Create parent folders top-down.
        $segs = $dest.Split('\')
        $path = ''
        for ($k = 0; $k -lt $segs.Count - 1; $k++) {
            $path = if ($path) { $path + '\' + $segs[$k] } else { $segs[$k] }
            if ($made.Add($path)) { $root.AddDirectory($path) }
        }

        try {
            $stream = [MDiscIO]::OpenRead($src, $dest.Replace('\', '/'))
            [MDiscIO]::Total += $stream.Length
        } catch {
            throw "Could not open '$src': $(Describe-Error $_)"
        }
        try {
            $root.AddFile($dest, $stream)
        } catch {
            throw "Could not add '$src' to the disc image as '$dest': $(Describe-Error $_). $(Describe-File $src)"
        }
        $i++
        if ($i % 250 -eq 0 -or $i -eq $total) {
            Emit @{ type = 'stage'; done = $i; total = $total }
        }
    }
    return $fs
}

try {
    switch ($Action) {
        'list' {
            $master = New-Object -ComObject IMAPI2.MsftDiscMaster2
            if (-not $master.IsSupportedEnvironment) { throw 'No optical drives found (IMAPI2 reports an unsupported environment).' }
            for ($n = 0; $n -lt $master.Count; $n++) {
                $id = $master.Item($n)
                $r = Get-Recorder $id
                $vols = @($r.VolumePathNames)
                Emit @{ type = 'drive'; id = $id; volume = $(if ($vols.Count) { [string]$vols[0] } else { '' });
                        name = ("{0} {1}" -f $r.VendorId.Trim(), $r.ProductId.Trim()) }
            }
        }
        'media' {
            Emit (Get-MediaInfo $Drive)
        }
        'burn' {
            $recorder = Get-Recorder $Drive
            $fmt = New-Object -ComObject IMAPI2.MsftDiscFormat2Data
            if (-not $fmt.IsRecorderSupported($recorder)) { throw 'This drive is not supported for data burning by IMAPI2.' }
            if (-not $fmt.IsCurrentMediaSupported($recorder)) { throw 'No writable disc in the drive, or IMAPI2 does not support this disc type. Try "Save ISO" and burn it with ImgBurn.' }
            $fmt.Recorder = $recorder
            $fmt.ClientName = 'MDiscArchiver'
            if (-not $fmt.MediaHeuristicallyBlank) { throw 'The disc in the drive is not blank.' }
            $free = $fmt.FreeSectorsOnMedia
            Emit @{ type = 'log'; msg = ("Media type {0}, {1:N1} GB free" -f $fmt.CurrentPhysicalMediaType, ($free * 2048 / 1e9)) }

            Emit @{ type = 'phase'; msg = 'Building disc image...' }
            $fs = New-Image $recorder
            $result = $fs.CreateResultImage()
            if ($result.TotalBlocks -gt $free) {
                throw ("Image is {0:N1} GB but the disc has {1:N1} GB free." -f ($result.TotalBlocks * 2048 / 1e9), ($free * 2048 / 1e9))
            }
            $fmt.ForceMediaToBeClosed = $true
            Emit @{ type = 'phase'; spin = $true; msg = ("Writing {0:N1} GB to disc. This can take an hour or more; do not unplug the drive." -f ($result.TotalBlocks * 2048 / 1e9)) }
            [MDiscIO]::StartReporting()
            $fmt.Write($result.ImageStream)
            Emit @{ type = 'log'; msg = 'Write finished.' }
        }
        'iso' {
            Emit @{ type = 'phase'; msg = 'Building disc image...' }
            $fs = New-Image $null
            $result = $fs.CreateResultImage()
            Emit @{ type = 'phase'; msg = "Writing ISO to $Out" }
            [MDiscIO]::SaveStream($result.ImageStream, $Out)
        }
        'eject' {
            $recorder = Get-Recorder $Drive
            $recorder.EjectMedia()
            Start-Sleep -Seconds 2
            try { $recorder.CloseTray(); Emit @{ type = 'log'; msg = 'Tray closed.' } }
            catch { Emit @{ type = 'log'; msg = 'Drive cannot close its tray by itself. Please reinsert the disc.' } }
        }
    }
    Emit @{ type = 'done' }
    exit 0
} catch {
    $msg = $_.Exception.Message
    $inner = $_.Exception
    while ($inner.InnerException) { $inner = $inner.InnerException }
    if ($inner -is [System.Runtime.InteropServices.COMException]) { $msg = "{0} (IMAPI error 0x{1:X8})" -f $msg, $inner.HResult }
    Emit @{ type = 'error'; msg = $msg }
    exit 1
}
