<# Creates an API key (printed once). .\scripts\create-key.ps1 my-app [-Admin] #>
param([Parameter(Mandatory)][string]$Name, [switch]$Admin)
$args_ = @("compose", "exec", "api", "python", "-m", "jarvis.cli", "create-key", $Name)
if ($Admin) { $args_ += "--admin" }
& docker @args_
