<?php
/**
 * Where Flask lives, in priority order. proxy.php probes /health on each and
 * uses the first one that answers.
 *
 * Every address must start with https://. proxy.php skips any that does not,
 * and always checks the server's certificate and host name, so sign-in
 * cookies, passwords and API keys never travel between Odin and HPC1 in the
 * clear. There is no setting to turn that check off.
 */
return [
    'upstreams' => [
        // Through Alberto's NGINX. Odin can reach HPC1 on 443, so this needs
        // no firewall change.
        'https://hpc1.csub.edu',
    ],
    'flask_prefix' => '/ab-sayed',

    // Shown if no upstream answers.
    'fallback_url' => 'https://hpc1.csub.edu/ab-sayed/',
];
