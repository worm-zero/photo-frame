plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// GitHub numbers each build; using it as the version lets each new build install over the last.
val buildNumber = (System.getenv("GITHUB_RUN_NUMBER") ?: "1").toInt()
val clientId = (project.findProperty("photoframe.clientId") as String?)?.trim() ?: ""
// Where the app looks for updates: this repository's GitHub releases.
val updateRepo = System.getenv("GITHUB_REPOSITORY") ?: "worm-zero/photo-frame"
// The signing key is restored from GitHub secrets by the build workflow.
val keystorePassword = System.getenv("KEYSTORE_PASSWORD") ?: ""

android {
    namespace = "app.photoframe"
    compileSdk = 35

    defaultConfig {
        applicationId = "app.photoframe"
        minSdk = 26
        targetSdk = 34
        versionCode = buildNumber
        versionName = "1.0.$buildNumber"
        buildConfigField("String", "DEFAULT_CLIENT_ID", "\"$clientId\"")
        buildConfigField("String", "UPDATE_REPO", "\"$updateRepo\"")
    }

    // One fixed key for every build, so updates install over the previous version
    // without losing the OneDrive sign-in. It is kept as a GitHub secret, never in the code.
    signingConfigs {
        create("frame") {
            storeFile = file("frame.keystore")
            storePassword = keystorePassword
            keyAlias = "frame"
            keyPassword = keystorePassword
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("frame")
        }
        debug {
            signingConfig = signingConfigs.getByName("frame")
        }
    }

    buildFeatures {
        buildConfig = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    lint {
        checkReleaseBuilds = false
        abortOnError = false
    }
}

dependencies {
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")
    // Standard Android settings screens, in the Material 3 style.
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.preference:preference-ktx:1.2.1")
    implementation("com.google.android.material:material:1.12.0")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.7")
}
