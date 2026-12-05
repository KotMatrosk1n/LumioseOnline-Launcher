# \\\\\Matroskin///:
param(
    [Parameter(Mandatory = $true)][string]$Output
)

# [Matroskin] Compile the importer against the Windows Imaging assemblies available to the launcher.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationCore, WindowsBase, System.Xaml
$assemblies = @([System.Windows.Media.Imaging.BitmapDecoder].Assembly.Location,
                [System.Windows.DependencyObject].Assembly.Location,
                [System.Xaml.XamlReader].Assembly.Location)
Add-Type -TypeDefinition (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'guild_logo_import.cs') -Raw) `
    -ReferencedAssemblies $assemblies -OutputAssembly $Output -OutputType ConsoleApplication
