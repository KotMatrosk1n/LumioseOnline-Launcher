// \\\\\Matroskin///:
using System;
using System.IO;
using System.IO.Compression;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Media;
using System.Windows.Media.Imaging;

public static class GuildLogoImport
{
    private const int MaxSide = 128;
    private const int MaxBytes = 1000000;
    private static readonly byte[] PngSignature = { 137, 80, 78, 71, 13, 10, 26, 10 };
    private static readonly uint[] CrcTable = MakeCrcTable();
    private static readonly int[,] Adam7 = {
        { 0, 0, 8, 8 }, { 4, 0, 8, 8 }, { 0, 4, 4, 8 }, { 2, 0, 4, 4 },
        { 0, 2, 2, 4 }, { 1, 0, 2, 2 }, { 0, 1, 1, 2 }
    };

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool MoveFileEx(string source, string destination, uint flags);

    [STAThread]
    public static int Main(string[] args)
    {
        if (args.Length != 2) return 1;
        string temp = null;
        try
        {
            string selected = null;
            foreach (string ext in new[] { ".png", ".jpg", ".jpeg" })
            {
                string file = Path.Combine(args[0], "guild-logo" + ext);
                if (!File.Exists(file)) continue;
                Require(selected == null, "Keep one guild-logo image in the logo folder.");
                selected = file;
            }
            Require(selected != null, "Put guild-logo.png, .jpg, or .jpeg in the logo folder.");
            byte[] pixels = Import(selected);
            string output = args[1];
            temp = output + "." + Guid.NewGuid().ToString("N") + ".tmp";
            File.WriteAllBytes(temp, pixels);
            const uint ReplaceExisting = 1;
            if (!MoveFileEx(temp, output, ReplaceExisting))
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
            temp = null;
            return 0;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine(ex.Message);
            return 1;
        }
        finally
        {
            if (temp != null && File.Exists(temp))
            {
                try { File.Delete(temp); }
                catch (IOException) {}
                catch (UnauthorizedAccessException) {}
            }
        }
    }

    public static byte[] Import(string path)
    {
        string ext = Path.GetExtension(path).ToLowerInvariant();
        bool png = ext == ".png";
        Require(png || ext == ".jpg" || ext == ".jpeg", "Choose a PNG, JPG, or JPEG file.");
        byte[] original;
        using (var file = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read))
        {
            Require(file.Length > 0 && file.Length <= MaxBytes, "The image must be 1 MB or less.");
            using (var reader = new BinaryReader(file))
                original = reader.ReadBytes((int)file.Length);
        }

        int width, height;
        using (var clean = new MemoryStream(original.Length))
        {
            // [Matroskin] Validate the container and rebuild a clean stream before invoking the system decoder.
            if (png) PreparePng(original, clean, out width, out height);
            else PrepareJpeg(original, clean, out width, out height);
            clean.Position = 0;
            const BitmapCreateOptions options = BitmapCreateOptions.PreservePixelFormat | BitmapCreateOptions.IgnoreColorProfile;
            BitmapDecoder decoder = png
                ? (BitmapDecoder)new PngBitmapDecoder(clean, options, BitmapCacheOption.OnLoad)
                : new JpegBitmapDecoder(clean, options, BitmapCacheOption.OnLoad);
            Require(decoder.Frames.Count == 1, "Choose a still image.");
            BitmapSource image = decoder.Frames[0];
            Require(image.PixelWidth == width && image.PixelHeight == height,
                "The image decoder did not confirm the dimensions.");
            if (image.Format != PixelFormats.Bgra32)
                image = new FormatConvertedBitmap(image, PixelFormats.Bgra32, null, 0);

            var pixels = new byte[8 + width * height * 4];
            pixels[0] = (byte)'G';
            pixels[1] = (byte)'L';
            pixels[2] = (byte)'O';
            pixels[3] = (byte)'G';
            pixels[4] = 1;
            pixels[5] = (byte)width;
            pixels[6] = (byte)height;
            // [Matroskin] The guest and relay use straight RGBA. Swap the Windows byte order and preserve alpha.
            image.CopyPixels(pixels, width * 4, 8);
            for (int p = 8; p < pixels.Length; p += 4)
            {
                byte blue = pixels[p];
                pixels[p] = pixels[p + 2];
                pixels[p + 2] = blue;
            }
            return pixels;
        }
    }

    private static void PreparePng(byte[] data, Stream clean, out int width, out int height)
    {
        using (var compressed = new MemoryStream())
            ReadPngChunks(data, clean, compressed, out width, out height);
    }

    private static void ReadPngChunks(byte[] data, Stream clean, MemoryStream compressed, out int width, out int height)
    {
        Require(Matches(data, 0, PngSignature), "The file contents do not match PNG.");
        clean.Write(PngSignature, 0, PngSignature.Length);
        width = height = 0;
        int pos = PngSignature.Length;
        while (data.Length - pos >= 12)
        {
            uint size = Read32(data, pos);
            Require(size <= data.Length - pos - 12, "The PNG is truncated.");
            int end = pos + 8 + (int)size;
            string name = Encoding.ASCII.GetString(data, pos + 4, 4);
            Require(Crc(data, pos + 4, end) == Read32(data, end), "The PNG has a damaged chunk.");
            if (pos == PngSignature.Length)
            {
                Require(name == "IHDR" && size == 13, "The PNG has an invalid header.");
                SetDimensions(Read32(data, pos + 8), Read32(data, pos + 12), out width, out height);
            }
            else Require(name != "IHDR", "The PNG has more than one header.");
            Require(name != "acTL" && name != "fcTL" && name != "fdAT", "Choose a still PNG.");
            bool keep = name == "IHDR" || name == "PLTE" || name == "tRNS" || name == "IDAT" || name == "IEND";
            Require(keep || (data[pos + 4] & 32) != 0, "The PNG uses an unsupported critical chunk.");
            if (name == "IDAT") compressed.Write(data, pos + 8, (int)size);
            if (keep) clean.Write(data, pos, (int)size + 12);
            pos = end + 4;
            if (name == "IEND")
            {
                Require(size == 0 && pos == data.Length, "The PNG has missing image data or trailing bytes.");
                VerifyPngPixels(data, compressed.GetBuffer(), (int)compressed.Length, width, height);
                return;
            }
        }
        throw new InvalidDataException("The PNG has no complete end marker.");
    }

    private static void VerifyPngPixels(byte[] header, byte[] compressed, int length, int width, int height)
    {
        int depth = header[24], color = header[25], interlace = header[28];
        bool basicDepth = depth == 1 || depth == 2 || depth == 4 || depth == 8;
        int channels;
        switch (color)
        {
            case 0: channels = basicDepth || depth == 16 ? 1 : 0; break;
            case 2: channels = depth == 8 || depth == 16 ? 3 : 0; break;
            case 3: channels = basicDepth ? 1 : 0; break;
            case 4: channels = depth == 8 || depth == 16 ? 2 : 0; break;
            case 6: channels = depth == 8 || depth == 16 ? 4 : 0; break;
            default: channels = 0; break;
        }
        Require(channels != 0 && header[26] == 0 && header[27] == 0 && interlace <= 1, "The PNG has invalid image settings.");
        Require(length >= 8 && (compressed[0] & 15) == 8 && (compressed[0] >> 4) <= 7 &&
            Read16(compressed, 0) % 31 == 0 && (compressed[1] & 32) == 0, "The PNG has an invalid compressed stream.");

        var row = new byte[1 + (width * depth * channels + 7) / 8];
        uint a = 1, b = 0;
        using (var raw = new MemoryStream(compressed, 2, length - 6))
        using (var inflate = new DeflateStream(raw, CompressionMode.Decompress))
        {
            int passes = interlace == 0 ? 1 : 7;
            for (int pass = 0; pass < passes; ++pass)
            {
                int x = interlace == 0 ? 0 : Adam7[pass, 0];
                int y = interlace == 0 ? 0 : Adam7[pass, 1];
                int dx = interlace == 0 ? 1 : Adam7[pass, 2];
                int dy = interlace == 0 ? 1 : Adam7[pass, 3];
                if (x >= width) continue;
                int span = (width - x + dx - 1) / dx;
                int bytes = 1 + (span * depth * channels + 7) / 8;
                for (; y < height; y += dy)
                {
                    int read = 0;
                    while (read < bytes)
                    {
                        int take = inflate.Read(row, read, bytes - read);
                        Require(take > 0, "The PNG has incomplete pixel data.");
                        read += take;
                    }
                    Require(row[0] <= 4, "The PNG has an invalid row filter.");
                    for (int i = 0; i < bytes; ++i)
                    {
                        a = (a + row[i]) % 65521u;
                        b = (b + a) % 65521u;
                    }
                }
            }
            Require(inflate.ReadByte() == -1 && (b << 16 | a) == Read32(compressed, length - 4),
                "The PNG pixel data has an invalid length or checksum.");
        }
    }

    private static void PrepareJpeg(byte[] data, Stream clean, out int width, out int height)
    {
        Require(data.Length >= 4 && data[0] == 255 && data[1] == 216, "The file contents do not match JPEG.");
        clean.Write(data, 0, 2);
        width = height = 0;
        int pos = 2;
        bool sawScan = false;
        while (pos < data.Length)
        {
            int start = pos;
            Require(data[pos++] == 255, "The JPEG has a damaged marker.");
            while (pos < data.Length && data[pos] == 255) ++pos;
            Require(pos < data.Length, "The JPEG is truncated.");
            int marker = data[pos++];
            if (marker == 217)
            {
                Require(sawScan && pos == data.Length, "The JPEG has missing image data or trailing bytes.");
                clean.Write(data, start, pos - start);
                return;
            }

            Require(data.Length - pos >= 2, "The JPEG is truncated.");
            int size = (int)Read16(data, pos);
            Require(size >= 2 && size <= data.Length - pos, "The JPEG has a damaged segment length.");
            bool frame = marker == 192 || marker == 193 || marker == 194;
            bool scan = marker == 218;
            if (frame)
            {
                Require(width == 0 && size >= 11 && data[pos + 2] == 8, "The JPEG has an unsupported frame.");
                int components = data[pos + 7];
                Require((components == 1 || components == 3 || components == 4) && size == 8 + 3 * components,
                    "The JPEG has an invalid frame.");
                SetDimensions(Read16(data, pos + 5), Read16(data, pos + 3), out width, out height);
            }
            bool adobe = marker == 238 && size == 14 && Encoding.ASCII.GetString(data, pos + 2, 5) == "Adobe";
            bool metadata = (marker >= 224 && marker <= 239) || marker == 254;
            bool table = marker == 196 || marker == 219 || marker == 221;
            Require(frame || scan || table || metadata, "The JPEG uses an unsupported marker.");
            pos += size;
            if (scan)
            {
                Require(width > 0 && size >= 8, "The JPEG has an invalid scan.");
                sawScan = true;
                int scanEnd = ReadScan(data, pos);
                Require(scanEnd > pos, "The JPEG scan has no image data.");
                pos = scanEnd;
            }
            if (!metadata || adobe) clean.Write(data, start, pos - start);
        }
        throw new InvalidDataException("The JPEG has no end marker.");
    }

    private static int ReadScan(byte[] data, int pos)
    {
        while (pos < data.Length)
        {
            if (data[pos++] != 255) continue;
            int start = pos - 1;
            while (pos < data.Length && data[pos] == 255) ++pos;
            if (pos == data.Length) break;
            int marker = data[pos];
            if (marker != 0 && (marker < 208 || marker > 215)) return start;
            ++pos;
        }
        throw new InvalidDataException("The JPEG scan is truncated.");
    }

    private static void SetDimensions(uint w, uint h, out int width, out int height)
    {
        Require(w > 0 && h > 0 && w <= MaxSide && h <= MaxSide, "The image must fit within 128 by 128 pixels.");
        width = (int)w;
        height = (int)h;
    }

    private static bool Matches(byte[] data, int pos, byte[] signature)
    {
        if (data.Length - pos < signature.Length) return false;
        for (int i = 0; i < signature.Length; ++i)
            if (data[pos + i] != signature[i]) return false;
        return true;
    }

    private static uint Read16(byte[] data, int pos)
    {
        return (uint)(data[pos] << 8 | data[pos + 1]);
    }

    private static uint Read32(byte[] data, int pos)
    {
        return (uint)data[pos] << 24 | (uint)data[pos + 1] << 16 | (uint)data[pos + 2] << 8 | data[pos + 3];
    }

    private static uint[] MakeCrcTable()
    {
        var table = new uint[256];
        for (uint i = 0; i < table.Length; ++i)
        {
            uint c = i;
            for (int bit = 0; bit < 8; ++bit)
                c = (c & 1) != 0 ? (c >> 1) ^ 0xedb88320u : c >> 1;
            table[i] = c;
        }
        return table;
    }

    private static uint Crc(byte[] data, int start, int end)
    {
        uint c = 0xffffffff;
        for (int i = start; i < end; ++i)
            c = CrcTable[(c ^ data[i]) & 255] ^ (c >> 8);
        return ~c;
    }

    private static void Require(bool condition, string message)
    {
        if (!condition) throw new InvalidDataException(message);
    }
}
