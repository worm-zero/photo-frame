plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// GitHub numbers each build; using it as the version lets each new build install over the last.
val buildNumber = (System.getenv("GITHUB_RUN_NUMBER") ?: "1").toInt()
val clientId = (project.findProperty("photoframe.clientId") as String?)?.trim() ?: ""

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
    }

    // A fixed key, kept in the (private) repository, so updates install over the
    // previous version without losing the OneDrive sign-in.
    signingConfigs {
        create("frame") {
            storeFile = file("frame.keystore")
            storePassword = "photoframe"
            keyAlias = "frame"
            keyPassword = "photoframe"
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
}
