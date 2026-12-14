# Sign in with npx.cmd wrangler@4 login or supply CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID.
# Use -PrepareOnly before uploading the folders through the Pages dashboard.
param([string]$Site = 'chanteh', [string]$Market = 'chanteh-prices', [string]$Mini = 'chanteh-miniapp', [switch]$PrepareOnly)
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $output = Join-Path ([IO.Path]::GetTempPath()) ('opencode\pages-' + [guid]::NewGuid())
    New-Item -ItemType Directory -Path $output -Force | Out-Null
    $projects = [ordered]@{ 'website'=$Site; 'website_prices'=$Market; 'miniapp/static'=$Mini }
    foreach ($source in $projects.Keys) {
        $project = $projects[$source]
        if ($project -notmatch '^[a-z0-9-]+$') { throw 'Invalid Pages project name' }
        $stage = Join-Path $output $project
        Copy-Item $source $stage -Recurse -ErrorAction Stop
        if ($project -eq $Mini) { Copy-Item website_prices/_worker.js $stage }
    }
    $files = Get-ChildItem $output -Recurse -File -Include *.html,*.css,sitemap.xml,robots.txt,_redirects
    foreach ($file in $files) {
        $original = [IO.File]::ReadAllText($file.FullName)
        $text = $original -replace 'https://(?:prices\.chanteh\.ir|chanteh-prices\.pages\.dev)/', "https://$Market.pages.dev/"
        $text = $text -replace 'https://(?:chanteh\.ir|chanteh\.pages\.dev)/', "https://$Site.pages.dev/"
        $text = $text.Replace('https://chanteh-miniapp.pages.dev/', "https://$Mini.pages.dev/")
        if ($file.Extension -in '.css','.html') { $text = $text.Replace('/miniapp/assets/', '/') }
        # Pages serves /articles/ and extensionless article URLs.
        $text = $text -replace '(/articles/[a-z0-9-]+)\.html', '$1'
        $text = $text -replace 'href="(\.\./|articles/)?index\.html', 'href="$1./'
        $text = $text.Replace('href=".././','href="../').Replace('href="articles/./','href="articles/')
        $text = $text -replace 'href="((?:articles/)?[a-z0-9-]+)\.html"', 'href="$1"'
        if ($text -cne $original) { [IO.File]::WriteAllText($file.FullName, $text) }
    }
    foreach ($project in $projects.Values) {
        $stage = Join-Path $output $project
        if ($PrepareOnly) {
            $zip = "$stage.zip"
            # The Windows .NET Framework default uses backslashes, which Pages treats as literal characters.
            $archive = [IO.Compression.ZipFile]::Open($zip, 'Create')
            try {
                foreach ($asset in Get-ChildItem $stage -Recurse -File) {
                    $entry = $asset.FullName.Substring($stage.Length + 1).Replace('\','/')
                    [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $asset.FullName, $entry) | Out-Null
                }
            } finally { $archive.Dispose() }
            Write-Output $zip
            continue
        }
        npx.cmd --yes wrangler@4 pages deploy $stage --project-name $project --branch main
        if ($LASTEXITCODE -ne 0) { throw "Pages deployment failed for $project" }
    }
} finally {
    Pop-Location
}
