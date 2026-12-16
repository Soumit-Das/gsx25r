import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

android {
    buildFeatures { buildConfig = true }
    namespace = "com.gsx25r.app"
    compileSdk = 35
    defaultConfig {
        applicationId = "com.gsx25r.app"
        minSdk = 26
        targetSdk = 35
        versionCode = 15
        versionName = "0.15"
        ndk { abiFilters += listOf("arm64-v8a") }      // Samsung M52 and most phones since 2017
    }
    // Release builds are signed with your own key (signing/keystore.properties, kept private, never shared).
    // Keep that folder backed up: every future update must be signed with the same key to install over the old app.
    val keyProps = Properties().apply { rootProject.file("signing/keystore.properties").takeIf { it.exists() }?.inputStream()?.use { load(it) } }
    signingConfigs {
        if (keyProps.isNotEmpty()) create("release") {
            storeFile = rootProject.file("signing/" + keyProps.getProperty("storeFile"))
            storePassword = keyProps.getProperty("storePassword")
            keyAlias = keyProps.getProperty("keyAlias")
            keyPassword = keyProps.getProperty("keyPassword")
        }
    }
    buildTypes {
        release {
            isMinifyEnabled = false
            isDebuggable = false
            if (keyProps.isNotEmpty()) signingConfig = signingConfigs.getByName("release")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
}

chaquopy {
    defaultConfig {
        version = "3.13"
        buildPython(providers.gradleProperty("gsx.buildPython").getOrElse("python3"))
        pip { install("pyserial"); install("pmtiles==3.8.2"); install("certifi") }   // serial port, offline map files, HTTPS certificates
        extractPackages("gsx")                        // the backend reads dashboard.html and bikes/*.json from disk
    }
}
